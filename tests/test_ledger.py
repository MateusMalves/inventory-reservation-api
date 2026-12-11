from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.models import Reservation, StockMovement


def test_ledger_reproduces_counters(client, make_product, reserve, db):
    make_product(stock=10)  # RESTOCK +10
    first = reserve(quantity=3, key="k1").json()  # RESERVE
    client.post(f"/reservations/{first['id']}/confirm")  # CONFIRM
    second = reserve(quantity=2, key="k2").json()  # RESERVE
    client.post(f"/reservations/{second['id']}/release")  # RELEASE
    client.post("/products/SKU-1/restock", json={"quantity": 5})  # RESTOCK
    third = reserve(quantity=1, key="k3").json()  # RESERVE
    db.execute(
        update(Reservation)
        .where(Reservation.id == third["id"])
        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    db.commit()
    client.post("/maintenance/expire-reservations")  # EXPIRE

    movements = client.get("/products/SKU-1/movements").json()
    types = [m["movement_type"] for m in movements["items"]]
    assert types == [
        "RESTOCK",
        "RESERVE",
        "CONFIRM",
        "RESERVE",
        "RELEASE",
        "RESTOCK",
        "RESERVE",
        "EXPIRE",
    ]

    product = client.get("/products/SKU-1").json()
    # Sum of signed deltas reproduces the counters.
    assert (
        sum(m["delta_on_hand"] for m in movements["items"]) == product["stock_on_hand"]
    )
    assert (
        sum(m["delta_reserved"] for m in movements["items"])
        == product["stock_reserved"]
    )
    # Balance chain: each row's balance is the previous plus its delta,
    # and the last row matches the product counters.
    on_hand = reserved = 0
    for movement in movements["items"]:
        on_hand += movement["delta_on_hand"]
        reserved += movement["delta_reserved"]
        assert movement["balance_on_hand_after"] == on_hand
        assert movement["balance_reserved_after"] == reserved
    assert on_hand == 12  # 10 - 3 confirmed + 5 restocked
    assert reserved == 0


def test_failed_operations_write_no_ledger_rows(client, make_product, reserve, db):
    make_product(stock=1)
    assert reserve(quantity=5, key="too-much").status_code == 409
    movements = db.scalars(select(StockMovement)).all()
    # Only the initial RESTOCK exists.
    assert [m.movement_type.value for m in movements] == ["RESTOCK"]


def test_movements_pagination(client, make_product):
    make_product(stock=1)
    for _ in range(3):
        client.post("/products/SKU-1/restock", json={"quantity": 1})
    page = client.get(
        "/products/SKU-1/movements", params={"limit": 2, "offset": 2}
    ).json()
    assert page["total"] == 4
    assert len(page["items"]) == 2
    assert page["items"][-1]["balance_on_hand_after"] == 4


def test_ledger_rows_cannot_be_updated_or_deleted(client, make_product, db):
    """Append-only is enforced by database triggers, not just app code."""
    import pytest
    from sqlalchemy import delete, text
    from sqlalchemy.exc import IntegrityError

    make_product(stock=10)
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

    # Raw SQL is rejected too.
    with pytest.raises(IntegrityError):
        db.execute(text("UPDATE stock_movements SET reason = 'tampered'"))
        db.commit()
    db.rollback()
    with pytest.raises(IntegrityError):
        db.execute(text("DELETE FROM stock_movements"))
        db.commit()
    db.rollback()

    db.expire_all()
    rows = db.scalars(select(StockMovement)).all()
    assert len(rows) == 1
    assert rows[0].delta_on_hand == 10
