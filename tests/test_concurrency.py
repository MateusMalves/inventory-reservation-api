from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import services
from app.errors import ApiError
from app.models import Product, Reservation, ReservationStatus


def test_concurrent_reservations_never_oversell(session_factory, db):
    """10 threads race for 5 units: exactly 5 win, stock never negative."""
    services.create_product(db, sku="SKU-1", name="Widget", initial_stock=5)

    barrier = threading.Barrier(10)
    outcomes: list[str] = []
    lock = threading.Lock()

    def attempt(index: int) -> None:
        session = session_factory()
        try:
            barrier.wait(timeout=10)
            services.create_reservation(
                session,
                sku="SKU-1",
                quantity=1,
                ttl_seconds=900,
                customer_reference=None,
                idempotency_key=f"race-{index}",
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

    db.expire_all()
    product = db.scalar(select(Product).where(Product.sku == "SKU-1"))
    assert product.stock_on_hand == 5
    assert product.stock_reserved == 5
    assert product.stock_available == 0


def _blind_first_lookup(monkeypatch):
    """Make the first Session.scalar call return None.

    Simulates the loser of a duplicate-creation race: its idempotency
    lookup ran before the winner committed, so it saw no existing row.
    """
    real_scalar = Session.scalar
    calls = {"count": 0}

    def fake_scalar(self, statement, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return real_scalar(self, statement, *args, **kwargs)

    monkeypatch.setattr(Session, "scalar", fake_scalar)


def test_concurrent_duplicate_key_replays_winner(session_factory, db, monkeypatch):
    services.create_product(db, sku="SKU-1", name="Widget", initial_stock=10)
    winner, created = services.create_reservation(
        db,
        sku="SKU-1",
        quantity=2,
        ttl_seconds=900,
        customer_reference=None,
        idempotency_key="dup-key",
    )
    assert created

    loser_session = session_factory()
    _blind_first_lookup(monkeypatch)
    replay, created_again = services.create_reservation(
        loser_session,
        sku="SKU-1",
        quantity=2,
        ttl_seconds=900,
        customer_reference=None,
        idempotency_key="dup-key",
    )
    assert not created_again
    assert replay.id == winner.id

    # The loser's stock hold was rolled back: reserved exactly once.
    db.expire_all()
    product = db.scalar(select(Product).where(Product.sku == "SKU-1"))
    assert product.stock_reserved == 2
    assert len(db.scalars(select(Reservation)).all()) == 1
    loser_session.close()


def test_concurrent_duplicate_key_different_payload_conflicts(
    session_factory, db, monkeypatch
):
    services.create_product(db, sku="SKU-1", name="Widget", initial_stock=10)
    services.create_reservation(
        db,
        sku="SKU-1",
        quantity=2,
        ttl_seconds=900,
        customer_reference=None,
        idempotency_key="dup-key",
    )

    loser_session = session_factory()
    _blind_first_lookup(monkeypatch)
    with pytest.raises(ApiError) as excinfo:
        services.create_reservation(
            loser_session,
            sku="SKU-1",
            quantity=3,
            ttl_seconds=900,
            customer_reference=None,
            idempotency_key="dup-key",
        )
    assert excinfo.value.code == "idempotency_conflict"

    db.expire_all()
    product = db.scalar(select(Product).where(Product.sku == "SKU-1"))
    assert product.stock_reserved == 2
    loser_session.close()


def test_concurrent_transitions_have_one_winner(session_factory, db):
    services.create_product(db, sku="SKU-1", name="Widget", initial_stock=10)
    reservation, _ = services.create_reservation(
        db,
        sku="SKU-1",
        quantity=4,
        ttl_seconds=900,
        customer_reference=None,
        idempotency_key="k1",
    )

    # Second session loads the reservation while still ACTIVE (stale view).
    other = session_factory()
    stale = other.get(Reservation, reservation.id)
    assert stale.status is ReservationStatus.ACTIVE

    services.transition_reservation(db, reservation.id, ReservationStatus.CONFIRMED)

    # The stale session now tries to release: conditional UPDATE loses.
    with pytest.raises(ApiError) as excinfo:
        services.transition_reservation(
            other, reservation.id, ReservationStatus.RELEASED
        )
    assert excinfo.value.code == "invalid_state"

    db.expire_all()
    product = db.scalar(select(Product).where(Product.sku == "SKU-1"))
    assert product.stock_on_hand == 6  # settled exactly once
    assert product.stock_reserved == 0
    other.close()


def test_concurrent_expire_sweeps_release_once(session_factory, db):
    services.create_product(db, sku="SKU-1", name="Widget", initial_stock=5)
    reservation, _ = services.create_reservation(
        db,
        sku="SKU-1",
        quantity=5,
        ttl_seconds=900,
        customer_reference=None,
        idempotency_key="k1",
    )
    db.execute(
        update(Reservation)
        .where(Reservation.id == reservation.id)
        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    db.commit()

    results: list[list[int]] = []
    barrier = threading.Barrier(2)

    def sweep() -> None:
        session = session_factory()
        try:
            barrier.wait(timeout=10)
            results.append(services.expire_reservations(session))
        finally:
            session.close()

    threads = [threading.Thread(target=sweep) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    # Exactly one sweep expired it; stock released exactly once.
    assert sorted(len(r) for r in results) == [0, 1]
    db.expire_all()
    product = db.scalar(select(Product).where(Product.sku == "SKU-1"))
    assert product.stock_reserved == 0
    assert product.stock_available == 5
