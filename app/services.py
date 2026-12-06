"""Reservation domain logic.

Concurrency strategy (the point of this project):

* No overselling: reserving stock is a single atomic conditional UPDATE
  (``... SET stock_reserved = stock_reserved + :qty
  WHERE stock_on_hand - stock_reserved >= :qty``). The database, not a
  Python check-then-act sequence, decides who gets the last units.
  On PostgreSQL the product row is additionally locked with
  SELECT ... FOR UPDATE when read for a mutation.
* Idempotent creation: unique idempotency key + request fingerprint.
  Check-then-insert races are resolved by catching IntegrityError,
  rolling back (which also undoes the stock hold), re-reading the
  winner and comparing fingerprints: same payload replays, different
  payload is a 409.
* State transitions: conditional UPDATE ... WHERE status = 'ACTIVE',
  so concurrent confirm/release/expire has exactly one winner.
* Every stock change writes a ledger row in the same transaction.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.errors import ApiError
from app.models import (
    MovementType,
    Product,
    Reservation,
    ReservationStatus,
    StockMovement,
    utcnow,
)


def _ensure_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _fingerprint(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def get_product(db: Session, sku: str, *, for_update: bool = False) -> Product:
    stmt = select(Product).where(Product.sku == sku)
    if for_update and db.bind is not None and db.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update()
    product = db.scalar(stmt)
    if product is None:
        raise ApiError(404, "product_not_found", f"product {sku!r} not found")
    return product


def _record_movement(
    db: Session,
    product: Product,
    movement_type: MovementType,
    *,
    delta_on_hand: int = 0,
    delta_reserved: int = 0,
    reservation_id: int | None = None,
    reason: str | None = None,
) -> None:
    """Append a ledger row. Caller must have refreshed product balances."""
    db.add(
        StockMovement(
            product_id=product.id,
            reservation_id=reservation_id,
            movement_type=movement_type,
            delta_on_hand=delta_on_hand,
            delta_reserved=delta_reserved,
            balance_on_hand_after=product.stock_on_hand,
            balance_reserved_after=product.stock_reserved,
            reason=reason,
        )
    )


def create_product(db: Session, *, sku: str, name: str, initial_stock: int) -> Product:
    product = Product(sku=sku, name=name, stock_on_hand=initial_stock, stock_reserved=0)
    db.add(product)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ApiError(
            409, "sku_already_exists", f"product {sku!r} already exists"
        ) from None
    if initial_stock:
        _record_movement(
            db,
            product,
            MovementType.RESTOCK,
            delta_on_hand=initial_stock,
            reason="initial stock",
        )
    db.commit()
    db.refresh(product)
    return product


def restock(db: Session, *, sku: str, quantity: int, reason: str | None) -> Product:
    product = get_product(db, sku, for_update=True)
    db.execute(
        update(Product)
        .where(Product.id == product.id)
        .values(
            stock_on_hand=Product.stock_on_hand + quantity,
            updated_at=utcnow(),
        )
    )
    db.refresh(product)
    _record_movement(
        db, product, MovementType.RESTOCK, delta_on_hand=quantity, reason=reason
    )
    db.commit()
    db.refresh(product)
    return product


def _resolve_existing(
    db: Session, idempotency_key: str, fingerprint: str
) -> Reservation | None:
    """Return the prior reservation for a replay, raise on conflict."""
    existing = db.scalar(
        select(Reservation).where(Reservation.idempotency_key == idempotency_key)
    )
    if existing is None:
        return None
    if existing.request_fingerprint != fingerprint:
        raise ApiError(
            409,
            "idempotency_conflict",
            "Idempotency-Key was already used with a different payload",
        )
    return existing


def create_reservation(
    db: Session,
    *,
    sku: str,
    quantity: int,
    ttl_seconds: int | None,
    customer_reference: str | None,
    idempotency_key: str,
    now: datetime | None = None,
) -> tuple[Reservation, bool]:
    """Create a reservation. Returns (reservation, created)."""
    now = now or utcnow()
    ttl = ttl_seconds if ttl_seconds is not None else settings.default_ttl_seconds
    fingerprint = _fingerprint(
        {
            "sku": sku,
            "quantity": quantity,
            "ttl_seconds": ttl,
            "customer_reference": customer_reference,
        }
    )

    existing = _resolve_existing(db, idempotency_key, fingerprint)
    if existing is not None:
        return existing, False

    product = get_product(db, sku, for_update=True)

    # Atomic conditional hold: the WHERE clause is the oversell guard.
    result = db.execute(
        update(Product)
        .where(
            Product.id == product.id,
            Product.stock_on_hand - Product.stock_reserved >= quantity,
        )
        .values(
            stock_reserved=Product.stock_reserved + quantity,
            updated_at=now,
        )
    )
    if result.rowcount == 0:
        db.rollback()
        raise ApiError(
            409,
            "insufficient_stock",
            f"not enough available stock for {sku!r}",
        )

    reservation = Reservation(
        product_id=product.id,
        quantity=quantity,
        status=ReservationStatus.ACTIVE,
        customer_reference=customer_reference,
        idempotency_key=idempotency_key,
        request_fingerprint=fingerprint,
        expires_at=now + timedelta(seconds=ttl),
    )
    db.add(reservation)
    try:
        db.flush()  # unique idempotency key is enforced here
    except IntegrityError:
        # Lost a concurrent duplicate-creation race. Rollback undoes our
        # stock hold too; then resolve against the winner.
        db.rollback()
        winner = _resolve_existing(db, idempotency_key, fingerprint)
        if winner is None:
            raise
        return winner, False

    db.refresh(product)
    _record_movement(
        db,
        product,
        MovementType.RESERVE,
        delta_reserved=quantity,
        reservation_id=reservation.id,
    )
    db.commit()
    db.refresh(reservation)
    return reservation, True


def _apply_transition(
    db: Session,
    reservation: Reservation,
    target: ReservationStatus,
    *,
    now: datetime,
) -> bool:
    """Conditionally move ACTIVE -> target and settle stock. One winner.

    Returns False (no changes committed) if a concurrent transition won.
    """
    result = db.execute(
        update(Reservation)
        .where(
            Reservation.id == reservation.id,
            Reservation.status == ReservationStatus.ACTIVE,
        )
        .values(status=target, updated_at=now)
    )
    if result.rowcount == 0:
        db.rollback()
        return False

    quantity = reservation.quantity
    if target is ReservationStatus.CONFIRMED:
        stock_stmt = (
            update(Product)
            .where(
                Product.id == reservation.product_id,
                Product.stock_on_hand >= quantity,
                Product.stock_reserved >= quantity,
            )
            .values(
                stock_on_hand=Product.stock_on_hand - quantity,
                stock_reserved=Product.stock_reserved - quantity,
                updated_at=now,
            )
        )
        movement = MovementType.CONFIRM
        deltas = {"delta_on_hand": -quantity, "delta_reserved": -quantity}
    else:  # RELEASED or EXPIRED: the hold simply goes back to available.
        stock_stmt = (
            update(Product)
            .where(
                Product.id == reservation.product_id,
                Product.stock_reserved >= quantity,
            )
            .values(
                stock_reserved=Product.stock_reserved - quantity,
                updated_at=now,
            )
        )
        movement = (
            MovementType.RELEASE
            if target is ReservationStatus.RELEASED
            else MovementType.EXPIRE
        )
        deltas = {"delta_reserved": -quantity}

    stock_result = db.execute(stock_stmt)
    if stock_result.rowcount == 0:
        db.rollback()
        raise ApiError(
            409,
            "stock_invariant_violation",
            "stock counters do not cover this reservation",
        )

    product = db.get(Product, reservation.product_id)
    db.refresh(product)
    _record_movement(
        db,
        product,
        movement,
        reservation_id=reservation.id,
        **deltas,
    )
    db.commit()
    db.refresh(reservation)
    return True


def _get_reservation(db: Session, reservation_id: int) -> Reservation:
    reservation = db.get(Reservation, reservation_id)
    if reservation is None:
        raise ApiError(
            404, "reservation_not_found", f"reservation {reservation_id} not found"
        )
    return reservation


def transition_reservation(
    db: Session,
    reservation_id: int,
    target: ReservationStatus,
    *,
    now: datetime | None = None,
) -> Reservation:
    """Confirm or release a reservation, with expiry enforced on confirm."""
    now = now or utcnow()
    reservation = _get_reservation(db, reservation_id)
    if reservation.status is not ReservationStatus.ACTIVE:
        raise ApiError(
            409,
            "invalid_state",
            f"reservation is {reservation.status.value}, not ACTIVE",
        )
    if (
        target is ReservationStatus.CONFIRMED
        and _ensure_utc(reservation.expires_at) <= now
    ):
        # Expire it (releasing the hold) instead of confirming stale stock.
        _apply_transition(db, reservation, ReservationStatus.EXPIRED, now=now)
        raise ApiError(
            409, "reservation_expired", "reservation expired before confirmation"
        )
    if not _apply_transition(db, reservation, target, now=now):
        db.refresh(reservation)
        raise ApiError(
            409,
            "invalid_state",
            f"reservation is {reservation.status.value}, not ACTIVE",
        )
    return reservation


def expire_reservations(
    db: Session, *, now: datetime | None = None, limit: int = 500
) -> list[int]:
    """Sweep ACTIVE reservations past their TTL. Safe to run repeatedly
    and concurrently: each expiry is a conditional transition, so a
    reservation is expired (and its stock released) at most once."""
    now = now or utcnow()
    candidate_ids = list(
        db.scalars(
            select(Reservation.id)
            .where(
                Reservation.status == ReservationStatus.ACTIVE,
                Reservation.expires_at <= now,
            )
            .order_by(Reservation.expires_at, Reservation.id)
            .limit(limit)
        )
    )
    expired: list[int] = []
    for reservation_id in candidate_ids:
        reservation = db.get(Reservation, reservation_id)
        if reservation is None:
            continue
        if _apply_transition(db, reservation, ReservationStatus.EXPIRED, now=now):
            expired.append(reservation_id)
    return expired
