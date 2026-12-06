from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import services
from app.database import get_db
from app.errors import ApiError
from app.models import Product, Reservation, ReservationStatus, StockMovement
from app.schemas import (
    ExpireSweepOut,
    MovementOut,
    Page,
    ProductCreate,
    ProductOut,
    ReservationCreate,
    ReservationOut,
    RestockRequest,
)
from app.security import require_api_key

router = APIRouter(dependencies=[Depends(require_api_key)])

Limit = Query(default=50, ge=1, le=200)
Offset = Query(default=0, ge=0)


def _page(items: list, total: int, limit: int, offset: int) -> Page:
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.post("/products", response_model=ProductOut, status_code=201)
def create_product(payload: ProductCreate, db: Session = Depends(get_db)):
    product = services.create_product(
        db, sku=payload.sku, name=payload.name, initial_stock=payload.initial_stock
    )
    return ProductOut.from_model(product)


@router.get("/products", response_model=Page)
def list_products(
    search: str | None = None,
    limit: int = Limit,
    offset: int = Offset,
    db: Session = Depends(get_db),
):
    stmt = select(Product)
    count_stmt = select(func.count()).select_from(Product)
    if search:
        like = f"%{search}%"
        condition = Product.sku.ilike(like) | Product.name.ilike(like)
        stmt = stmt.where(condition)
        count_stmt = count_stmt.where(condition)
    total = db.scalar(count_stmt) or 0
    rows = db.scalars(
        stmt.order_by(Product.sku, Product.id).limit(limit).offset(offset)
    ).all()
    return _page([ProductOut.from_model(p) for p in rows], total, limit, offset)


@router.get("/products/{sku}", response_model=ProductOut)
def get_product(sku: str, db: Session = Depends(get_db)):
    return ProductOut.from_model(services.get_product(db, sku))


@router.post("/products/{sku}/restock", response_model=ProductOut)
def restock(sku: str, payload: RestockRequest, db: Session = Depends(get_db)):
    product = services.restock(
        db, sku=sku, quantity=payload.quantity, reason=payload.reason
    )
    return ProductOut.from_model(product)


@router.get("/products/{sku}/movements", response_model=Page)
def list_movements(
    sku: str,
    limit: int = Limit,
    offset: int = Offset,
    db: Session = Depends(get_db),
):
    product = services.get_product(db, sku)
    total = (
        db.scalar(
            select(func.count())
            .select_from(StockMovement)
            .where(StockMovement.product_id == product.id)
        )
        or 0
    )
    rows = db.scalars(
        select(StockMovement)
        .where(StockMovement.product_id == product.id)
        .order_by(StockMovement.created_at, StockMovement.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return _page([MovementOut.from_model(m) for m in rows], total, limit, offset)


@router.post("/reservations", response_model=ReservationOut)
def create_reservation(
    payload: ReservationCreate,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise ApiError(
            400,
            "idempotency_key_required",
            "Idempotency-Key header is required",
        )
    reservation, created = services.create_reservation(
        db,
        sku=payload.sku,
        quantity=payload.quantity,
        ttl_seconds=payload.ttl_seconds,
        customer_reference=payload.customer_reference,
        idempotency_key=idempotency_key,
    )
    response.status_code = 201 if created else 200
    return ReservationOut.from_model(reservation)


@router.get("/reservations", response_model=Page)
def list_reservations(
    status: ReservationStatus | None = None,
    sku: str | None = None,
    limit: int = Limit,
    offset: int = Offset,
    db: Session = Depends(get_db),
):
    stmt = select(Reservation).join(Product)
    count_stmt = select(func.count()).select_from(Reservation).join(Product)
    if status is not None:
        stmt = stmt.where(Reservation.status == status)
        count_stmt = count_stmt.where(Reservation.status == status)
    if sku:
        stmt = stmt.where(Product.sku == sku)
        count_stmt = count_stmt.where(Product.sku == sku)
    total = db.scalar(count_stmt) or 0
    rows = db.scalars(
        stmt.order_by(Reservation.created_at, Reservation.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return _page([ReservationOut.from_model(r) for r in rows], total, limit, offset)


@router.get("/reservations/{reservation_id}", response_model=ReservationOut)
def get_reservation(reservation_id: int, db: Session = Depends(get_db)):
    reservation = db.get(Reservation, reservation_id)
    if reservation is None:
        raise ApiError(
            404, "reservation_not_found", f"reservation {reservation_id} not found"
        )
    return ReservationOut.from_model(reservation)


@router.post("/reservations/{reservation_id}/confirm", response_model=ReservationOut)
def confirm_reservation(reservation_id: int, db: Session = Depends(get_db)):
    reservation = services.transition_reservation(
        db, reservation_id, ReservationStatus.CONFIRMED
    )
    return ReservationOut.from_model(reservation)


@router.post("/reservations/{reservation_id}/release", response_model=ReservationOut)
def release_reservation(reservation_id: int, db: Session = Depends(get_db)):
    reservation = services.transition_reservation(
        db, reservation_id, ReservationStatus.RELEASED
    )
    return ReservationOut.from_model(reservation)


@router.post("/maintenance/expire-reservations", response_model=ExpireSweepOut)
def expire_reservations(db: Session = Depends(get_db)):
    """Release every ACTIVE reservation past its TTL.

    Intended to be called by a scheduler/cron; idempotent and safe to
    run concurrently (each expiry is a conditional transition).
    """
    expired_ids = services.expire_reservations(db)
    return ExpireSweepOut(
        expired_count=len(expired_ids), expired_reservation_ids=expired_ids
    )
