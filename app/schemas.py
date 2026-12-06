from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, Field

SKU_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"


def _as_utc(value: datetime) -> datetime:
    """SQLite returns naive datetimes; stored values are always UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class ProductCreate(BaseModel):
    sku: str = Field(pattern=SKU_PATTERN)
    name: str = Field(min_length=1, max_length=200)
    initial_stock: int = Field(default=0, ge=0, le=10_000_000)


class RestockRequest(BaseModel):
    quantity: int = Field(gt=0, le=10_000_000)
    reason: str | None = Field(default=None, max_length=500)


class ProductOut(BaseModel):
    sku: str
    name: str
    stock_on_hand: int
    stock_reserved: int
    stock_available: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, product) -> ProductOut:
        return cls(
            sku=product.sku,
            name=product.name,
            stock_on_hand=product.stock_on_hand,
            stock_reserved=product.stock_reserved,
            stock_available=product.stock_available,
            created_at=_as_utc(product.created_at),
            updated_at=_as_utc(product.updated_at),
        )


class ReservationCreate(BaseModel):
    sku: str = Field(pattern=SKU_PATTERN)
    quantity: int = Field(gt=0, le=1_000_000)
    ttl_seconds: int | None = Field(default=None, ge=1, le=86_400)
    customer_reference: str | None = Field(default=None, max_length=120)


class ReservationOut(BaseModel):
    id: int
    sku: str
    quantity: int
    status: str
    customer_reference: str | None
    expires_at: datetime
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, reservation) -> ReservationOut:
        return cls(
            id=reservation.id,
            sku=reservation.product.sku,
            quantity=reservation.quantity,
            status=reservation.status.value,
            customer_reference=reservation.customer_reference,
            expires_at=_as_utc(reservation.expires_at),
            created_at=_as_utc(reservation.created_at),
            updated_at=_as_utc(reservation.updated_at),
        )


class MovementOut(BaseModel):
    id: int
    sku: str
    reservation_id: int | None
    movement_type: str
    delta_on_hand: int
    delta_reserved: int
    balance_on_hand_after: int
    balance_reserved_after: int
    reason: str | None
    created_at: datetime

    @classmethod
    def from_model(cls, movement) -> MovementOut:
        return cls(
            id=movement.id,
            sku=movement.product.sku,
            reservation_id=movement.reservation_id,
            movement_type=movement.movement_type.value,
            delta_on_hand=movement.delta_on_hand,
            delta_reserved=movement.delta_reserved,
            balance_on_hand_after=movement.balance_on_hand_after,
            balance_reserved_after=movement.balance_reserved_after,
            reason=movement.reason,
            created_at=_as_utc(movement.created_at),
        )


class Page(BaseModel):
    items: list
    total: int
    limit: int
    offset: int


class ExpireSweepOut(BaseModel):
    expired_count: int
    expired_reservation_ids: list[int]
