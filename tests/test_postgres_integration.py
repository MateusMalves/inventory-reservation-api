"""PostgreSQL integration tests: real row locks and constraints.

Gated by TEST_DATABASE_URL; skipped locally, run in CI against a
postgres:16 service. The schema is created by Alembic migrations in CI
before these run; here we only reset data between tests.
"""

from __future__ import annotations

import os
import threading

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import sessionmaker

from app import services
from app.database import make_engine
from app.errors import ApiError
from app.models import Product, Reservation, StockMovement

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        not TEST_DATABASE_URL.startswith("postgresql"),
        reason="TEST_DATABASE_URL not set to a PostgreSQL URL",
    ),
]


@pytest.fixture()
def pg_session_factory():
    engine = make_engine(TEST_DATABASE_URL)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    session.execute(delete(StockMovement))
    session.execute(delete(Reservation))
    session.execute(delete(Product))
    session.commit()
    session.close()
    yield factory
    engine.dispose()


def test_postgres_concurrent_reservations_never_oversell(pg_session_factory):
    db = pg_session_factory()
    services.create_product(db, sku="SKU-PG", name="Widget", initial_stock=5)
    db.close()

    barrier = threading.Barrier(10)
    outcomes: list[str] = []
    lock = threading.Lock()

    def attempt(index: int) -> None:
        session = pg_session_factory()
        try:
            barrier.wait(timeout=10)
            services.create_reservation(
                session,
                sku="SKU-PG",
                quantity=1,
                ttl_seconds=900,
                customer_reference=None,
                idempotency_key=f"pg-race-{index}",
            )
            outcome = "created"
        except ApiError as exc:
            outcome = exc.code
        finally:
            session.close()
        with lock:
            outcomes.append(outcome)

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert outcomes.count("created") == 5
    assert outcomes.count("insufficient_stock") == 5

    db = pg_session_factory()
    product = db.scalar(select(Product).where(Product.sku == "SKU-PG"))
    assert product.stock_reserved == 5
    assert product.stock_available == 0
    db.close()


def test_postgres_duplicate_key_race_replays(pg_session_factory):
    db = pg_session_factory()
    services.create_product(db, sku="SKU-PG", name="Widget", initial_stock=10)
    db.close()

    barrier = threading.Barrier(2)
    results: list[tuple[int, bool]] = []
    lock = threading.Lock()

    def attempt() -> None:
        session = pg_session_factory()
        try:
            barrier.wait(timeout=10)
            reservation, created = services.create_reservation(
                session,
                sku="SKU-PG",
                quantity=2,
                ttl_seconds=900,
                customer_reference=None,
                idempotency_key="pg-dup-key",
            )
            with lock:
                results.append((reservation.id, created))
        finally:
            session.close()

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(results) == 2
    assert results[0][0] == results[1][0]  # same reservation
    assert sorted(created for _id, created in results) == [False, True]

    db = pg_session_factory()
    product = db.scalar(select(Product).where(Product.sku == "SKU-PG"))
    assert product.stock_reserved == 2  # held once
    db.close()
