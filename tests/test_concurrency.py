from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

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


def _race_same_key(session_factory, attempts):
    """Run create_reservation attempts concurrently; collect outcomes."""
    barrier = threading.Barrier(len(attempts))
    outcomes = []
    lock = threading.Lock()

    def attempt(kwargs):
        session = session_factory()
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


def test_duplicate_key_race_for_last_units_replays(session_factory, db):
    """Regression: two simultaneous requests, same key, reserving the
    last 5 units. The loser must replay the winner (200), not fail
    with insufficient_stock just because the winner took the stock."""
    services.create_product(db, sku="SKU-1", name="Widget", initial_stock=5)
    attempt = dict(
        sku="SKU-1",
        quantity=5,
        ttl_seconds=900,
        customer_reference=None,
        idempotency_key="last-units",
    )
    outcomes = _race_same_key(session_factory, [attempt, dict(attempt)])

    assert sorted(o[0] for o in outcomes) == ["ok", "ok"], outcomes
    assert outcomes[0][1] == outcomes[1][1]  # same reservation
    assert sorted(o[2] for o in outcomes) == [False, True]  # one replay

    db.expire_all()
    product = db.scalar(select(Product).where(Product.sku == "SKU-1"))
    assert product.stock_reserved == 5  # held exactly once
    assert len(db.scalars(select(Reservation)).all()) == 1


def test_duplicate_key_race_different_payload_conflicts(session_factory, db):
    """Same key, different payload, racing for the last units: the
    loser gets idempotency_conflict, not insufficient_stock."""
    services.create_product(db, sku="SKU-1", name="Widget", initial_stock=5)
    outcomes = _race_same_key(
        session_factory,
        [
            dict(
                sku="SKU-1",
                quantity=5,
                ttl_seconds=900,
                customer_reference=None,
                idempotency_key="dup-key",
            ),
            dict(
                sku="SKU-1",
                quantity=4,
                ttl_seconds=900,
                customer_reference=None,
                idempotency_key="dup-key",
            ),
        ],
    )
    assert sorted(o[0] for o in outcomes) == ["error", "ok"], outcomes
    error = next(o for o in outcomes if o[0] == "error")
    assert error[1] == "idempotency_conflict"

    db.expire_all()
    assert len(db.scalars(select(Reservation)).all()) == 1


def test_duplicate_key_race_across_skus_conflicts(session_factory, db):
    """Same key against different SKUs: claim serializes on the key,
    so the loser conflicts even though its SKU has no stock at all
    (stock evaluation must not pre-empt key resolution)."""
    services.create_product(db, sku="SKU-A", name="A", initial_stock=5)
    services.create_product(db, sku="SKU-B", name="B", initial_stock=0)
    outcomes = _race_same_key(
        session_factory,
        [
            dict(
                sku="SKU-A",
                quantity=5,
                ttl_seconds=900,
                customer_reference=None,
                idempotency_key="cross-sku",
            ),
            dict(
                sku="SKU-B",
                quantity=5,
                ttl_seconds=900,
                customer_reference=None,
                idempotency_key="cross-sku",
            ),
        ],
    )
    # Whichever wins the claim: if A wins, B conflicts; if B wins the
    # claim it fails on stock, releases the claim, and A then succeeds.
    # Either way exactly one reservation exists and no outcome is a
    # spurious success; insufficient_stock may only appear for the
    # claim owner itself, never masking a committed winner.
    db.expire_all()
    reservations = db.scalars(select(Reservation)).all()
    assert len(reservations) == 1
    assert reservations[0].quantity == 5
    product_a = db.scalar(select(Product).where(Product.sku == "SKU-A"))
    assert product_a.stock_reserved == 5
    assert sorted(o[0] for o in outcomes) == ["error", "ok"], outcomes
    error = next(o for o in outcomes if o[0] == "error")
    assert error[1] in ("idempotency_conflict", "insufficient_stock")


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
