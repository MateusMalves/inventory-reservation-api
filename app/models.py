from __future__ import annotations

import enum
from datetime import UTC, datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.db_guards import install_ledger_guard


def utcnow() -> datetime:
    return datetime.now(UTC)


class ReservationStatus(enum.StrEnum):
    ACTIVE = "ACTIVE"
    CONFIRMED = "CONFIRMED"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"


class MovementType(enum.StrEnum):
    RESTOCK = "RESTOCK"
    RESERVE = "RESERVE"
    CONFIRM = "CONFIRM"
    RELEASE = "RELEASE"
    EXPIRE = "EXPIRE"


class Product(Base):
    """A SKU and its stock counters.

    Invariant (enforced by CHECK constraints and atomic conditional
    updates): 0 <= stock_reserved <= stock_on_hand.
    Available stock is always stock_on_hand - stock_reserved.
    """

    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("stock_on_hand >= 0", name="ck_products_on_hand_non_negative"),
        CheckConstraint(
            "stock_reserved >= 0", name="ck_products_reserved_non_negative"
        ),
        CheckConstraint(
            "stock_reserved <= stock_on_hand",
            name="ck_products_reserved_lte_on_hand",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    stock_on_hand: Mapped[int] = mapped_column(Integer, default=0)
    stock_reserved: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    reservations: Mapped[list[Reservation]] = relationship(back_populates="product")
    movements: Mapped[list[StockMovement]] = relationship(back_populates="product")

    @property
    def stock_available(self) -> int:
        return self.stock_on_hand - self.stock_reserved


class Reservation(Base):
    """A time-boxed hold on stock.

    State machine: ACTIVE -> CONFIRMED | RELEASED | EXPIRED. Terminal
    states never transition again; transitions are conditional UPDATEs
    (WHERE status = 'ACTIVE') so concurrent confirm/release/expire has
    exactly one winner.
    """

    __tablename__ = "reservations"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_reservations_quantity_positive"),
        Index("ix_reservations_status_expires", "status", "expires_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    quantity: Mapped[int] = mapped_column(Integer)
    status: Mapped[ReservationStatus] = mapped_column(
        Enum(ReservationStatus, name="reservationstatus"),
        default=ReservationStatus.ACTIVE,
        index=True,
    )
    customer_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    product: Mapped[Product] = relationship(back_populates="reservations")


class IdempotencyClaim(Base):
    """Atomic claim on an Idempotency-Key, taken before stock is checked.

    Inserting the claim is the first write of create_reservation, in the
    same transaction as the reservation it will point to. A concurrent
    request with the same key blocks on the unique primary key until the
    winner commits or rolls back: on commit it resolves as replay (same
    fingerprint) or 409 conflict (different fingerprint) *before* any
    stock evaluation, so it can never be misreported as
    insufficient_stock; on rollback (e.g. winner had no stock) the
    claim vanishes and the waiter proceeds as the new owner. This holds
    across SKUs because the dispute is serialized on the key itself,
    not on a product row.
    """

    __tablename__ = "idempotency_claims"

    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    reservation_id: Mapped[int | None] = mapped_column(
        ForeignKey("reservations.id"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class StockMovement(Base):
    """Append-only stock ledger / audit trail.

    Every stock change writes one row in the same transaction as the
    counter update, with signed deltas and the balances after the
    change. Summing the deltas per product must reproduce the current
    counters; tests assert that. UPDATE/DELETE are rejected by
    database triggers (app.db_guards), not just by application code.
    """

    __tablename__ = "stock_movements"
    __table_args__ = (
        CheckConstraint(
            "balance_on_hand_after >= 0", name="ck_movements_on_hand_non_negative"
        ),
        CheckConstraint(
            "balance_reserved_after >= 0",
            name="ck_movements_reserved_non_negative",
        ),
        Index("ix_movements_product_created", "product_id", "created_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    reservation_id: Mapped[int | None] = mapped_column(
        ForeignKey("reservations.id"), nullable=True, index=True
    )
    movement_type: Mapped[MovementType] = mapped_column(
        Enum(MovementType, name="movementtype"), index=True
    )
    delta_on_hand: Mapped[int] = mapped_column(Integer, default=0)
    delta_reserved: Mapped[int] = mapped_column(Integer, default=0)
    balance_on_hand_after: Mapped[int] = mapped_column(Integer)
    balance_reserved_after: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )

    product: Mapped[Product] = relationship(back_populates="movements")


@event.listens_for(StockMovement.__table__, "after_create")
def _install_ledger_guard_on_create(target, connection, **kwargs) -> None:
    """create_all path (SQLite local/tests) gets the same triggers the
    Alembic migration installs on PostgreSQL."""
    install_ledger_guard(connection)
