"""PostgreSQL integration tests: real row locks and constraints.

Gated by TEST_DATABASE_URL; skipped locally, run in CI against a
postgres:16 service. The schema is created by Alembic migrations in CI
before these run; here we only reset data between tests.
"""

from __future__ import annotations

import os
import threading

import pytest
from sqlalchemy import delete, select, text, update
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
    # TRUNCATE bypasses the append-only row triggers (test reset only;
    # UPDATE/DELETE on stock_movements are rejected, tested below).
    session.execute(
        text(
            "TRUNCATE stock_movements, idempotency_claims, reservations, "
            "products RESTART IDENTITY CASCADE"
        )
    )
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


def _pg_race(pg_session_factory, attempts):
    barrier = threading.Barrier(len(attempts))
    outcomes = []
    lock = threading.Lock()

    def attempt(kwargs):
        session = pg_session_factory()
        try:
            barrier.wait(timeout=10)
            reservation, created = services.create_reservation(session, **kwargs)
            outcome = ("ok", reservation.id, created)
        except ApiError as exc:
            outcome = ("error", exc.code, None)
        finally:
            session.close()
        with lock:
            outcomes.append(outcome)

    threads = [threading.Thread(target=attempt, args=(kw,)) for kw in attempts]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return outcomes


def test_postgres_duplicate_key_race_for_last_units_replays(pg_session_factory):
    """Exact stock: same key reserving the last 5 units concurrently.
    Loser replays the winner instead of insufficient_stock."""
    db = pg_session_factory()
    services.create_product(db, sku="SKU-PG", name="Widget", initial_stock=5)
    db.close()

    attempt = dict(
        sku="SKU-PG",
        quantity=5,
        ttl_seconds=900,
        customer_reference=None,
        idempotency_key="pg-last-units",
    )
    outcomes = _pg_race(pg_session_factory, [attempt, dict(attempt)])
    assert sorted(o[0] for o in outcomes) == ["ok", "ok"], outcomes
    assert outcomes[0][1] == outcomes[1][1]
    assert sorted(o[2] for o in outcomes) == [False, True]

    db = pg_session_factory()
    product = db.scalar(select(Product).where(Product.sku == "SKU-PG"))
    assert product.stock_reserved == 5
    assert len(db.scalars(select(Reservation)).all()) == 1
    db.close()


def test_postgres_duplicate_key_different_payload_conflicts(pg_session_factory):
    db = pg_session_factory()
    services.create_product(db, sku="SKU-PG", name="Widget", initial_stock=5)
    db.close()

    outcomes = _pg_race(
        pg_session_factory,
        [
            dict(
                sku="SKU-PG",
                quantity=5,
                ttl_seconds=900,
                customer_reference=None,
                idempotency_key="pg-dup-diff",
            ),
            dict(
                sku="SKU-PG",
                quantity=4,
                ttl_seconds=900,
                customer_reference=None,
                idempotency_key="pg-dup-diff",
            ),
        ],
    )
    assert sorted(o[0] for o in outcomes) == ["error", "ok"], outcomes
    error = next(o for o in outcomes if o[0] == "error")
    assert error[1] == "idempotency_conflict"


def test_postgres_ledger_is_append_only(pg_session_factory):
    from sqlalchemy.exc import IntegrityError

    db = pg_session_factory()
    services.create_product(db, sku="SKU-PG", name="Widget", initial_stock=10)
    movement = db.scalars(select(StockMovement)).first()
    assert movement is not None

    with pytest.raises(IntegrityError):
        db.execute(
            update(StockMovement)
            .where(StockMovement.id == movement.id)
            .values(delta_on_hand=999)
        )
        db.commit()
    db.rollback()

    with pytest.raises(IntegrityError):
        db.execute(delete(StockMovement).where(StockMovement.id == movement.id))
        db.commit()
    db.rollback()

    db.expire_all()
    rows = db.scalars(select(StockMovement)).all()
    assert len(rows) == 1
    assert rows[0].delta_on_hand == 10
    db.close()
