"""Seed fictional demo data. Safe to re-run (idempotent keys + SKU checks).

Usage: python -m scripts.seed_demo
"""

from __future__ import annotations

from sqlalchemy import select

from app import services
from app.database import SessionLocal, init_db
from app.errors import ApiError
from app.models import Product, ReservationStatus

DEMO_PRODUCTS = [
    ("SKU-KEYBOARD-01", "Mechanical keyboard (demo)", 25),
    ("SKU-MOUSE-01", "Wireless mouse (demo)", 40),
    ("SKU-MONITOR-01", "27in monitor (demo)", 8),
]


def main() -> None:
    init_db()
    db = SessionLocal()
    try:
        for sku, name, stock in DEMO_PRODUCTS:
            if db.scalar(select(Product).where(Product.sku == sku)) is None:
                services.create_product(db, sku=sku, name=name, initial_stock=stock)
                print(f"created {sku} with {stock} units")

        reservation, created = services.create_reservation(
            db,
            sku="SKU-KEYBOARD-01",
            quantity=2,
            ttl_seconds=3600,
            customer_reference="demo-order-001",
            idempotency_key="seed-demo-order-001",
        )
        print(
            f"reservation {reservation.id} "
            f"({'created' if created else 'replayed'}) "
            f"status={reservation.status.value}"
        )
        if created:
            services.transition_reservation(
                db, reservation.id, ReservationStatus.CONFIRMED
            )
            print(f"reservation {reservation.id} confirmed")

        for sku, _name, _stock in DEMO_PRODUCTS:
            product = services.get_product(db, sku)
            print(
                f"{sku}: on_hand={product.stock_on_hand} "
                f"reserved={product.stock_reserved} "
                f"available={product.stock_available}"
            )
    except ApiError as exc:
        print(f"seed stopped: {exc.code}: {exc.message}")
        raise SystemExit(1) from exc
    finally:
        db.close()


if __name__ == "__main__":
    main()
