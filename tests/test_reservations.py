from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.models import Reservation


def test_reserve_holds_stock(client, make_product, reserve):
    make_product(stock=10)
    response = reserve(quantity=3)
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "ACTIVE"
    assert body["quantity"] == 3

    product = client.get("/products/SKU-1").json()
    assert product["stock_on_hand"] == 10
    assert product["stock_reserved"] == 3
    assert product["stock_available"] == 7


def test_reserve_more_than_available_is_409(client, make_product, reserve):
    make_product(stock=2)
    response = reserve(quantity=3)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "insufficient_stock"
    # Failed reservation holds nothing.
    assert client.get("/products/SKU-1").json()["stock_reserved"] == 0


def test_reserve_unknown_sku_is_404(make_product, reserve):
    make_product()
    response = reserve(sku="NOPE")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "product_not_found"


def test_missing_idempotency_key_is_400(client, make_product):
    make_product()
    response = client.post("/reservations", json={"sku": "SKU-1", "quantity": 1})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "idempotency_key_required"


def test_idempotent_replay_returns_original(client, make_product, reserve):
    make_product(stock=10)
    first = reserve(quantity=2, key="same-key")
    second = reserve(quantity=2, key="same-key")
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    # Stock held once, not twice.
    assert client.get("/products/SKU-1").json()["stock_reserved"] == 2


def test_idempotency_conflict_is_409(make_product, reserve):
    make_product(stock=10)
    assert reserve(quantity=2, key="same-key").status_code == 201
    conflict = reserve(quantity=3, key="same-key")
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"


def test_confirm_settles_stock(client, make_product, reserve):
    make_product(stock=10)
    reservation_id = reserve(quantity=4).json()["id"]
    response = client.post(f"/reservations/{reservation_id}/confirm")
    assert response.status_code == 200
    assert response.json()["status"] == "CONFIRMED"

    product = client.get("/products/SKU-1").json()
    assert product["stock_on_hand"] == 6
    assert product["stock_reserved"] == 0
    assert product["stock_available"] == 6


def test_release_returns_stock(client, make_product, reserve):
    make_product(stock=5)
    reservation_id = reserve(quantity=5).json()["id"]
    assert reserve(quantity=1, key="key-2").status_code == 409

    response = client.post(f"/reservations/{reservation_id}/release")
    assert response.status_code == 200
    assert response.json()["status"] == "RELEASED"
    assert client.get("/products/SKU-1").json()["stock_available"] == 5
    # And the freed stock can be reserved again.
    assert reserve(quantity=5, key="key-3").status_code == 201


def test_double_confirm_is_409(client, make_product, reserve):
    make_product(stock=10)
    reservation_id = reserve(quantity=1).json()["id"]
    assert client.post(f"/reservations/{reservation_id}/confirm").status_code == 200
    again = client.post(f"/reservations/{reservation_id}/confirm")
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "invalid_state"
    # Stock settled exactly once.
    assert client.get("/products/SKU-1").json()["stock_on_hand"] == 9


def test_confirm_after_release_is_409(client, make_product, reserve):
    make_product(stock=10)
    reservation_id = reserve(quantity=1).json()["id"]
    client.post(f"/reservations/{reservation_id}/release")
    response = client.post(f"/reservations/{reservation_id}/confirm")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_state"


def _force_expire(db, reservation_id: int) -> None:
    db.execute(
        update(Reservation)
        .where(Reservation.id == reservation_id)
        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    db.commit()


def test_expire_sweep_releases_stock(client, make_product, reserve, db):
    make_product(stock=5)
    reservation_id = reserve(quantity=5).json()["id"]
    _force_expire(db, reservation_id)

    sweep = client.post("/maintenance/expire-reservations")
    assert sweep.status_code == 200
    assert sweep.json() == {
        "expired_count": 1,
        "expired_reservation_ids": [reservation_id],
    }
    product = client.get("/products/SKU-1").json()
    assert product["stock_reserved"] == 0
    assert product["stock_available"] == 5
    fetched = client.get(f"/reservations/{reservation_id}").json()
    assert fetched["status"] == "EXPIRED"

    # Sweeping again is a no-op (idempotent).
    again = client.post("/maintenance/expire-reservations").json()
    assert again["expired_count"] == 0


def test_sweep_ignores_unexpired(client, make_product, reserve):
    make_product(stock=5)
    reserve(quantity=1, ttl_seconds=3600)
    assert client.post("/maintenance/expire-reservations").json()["expired_count"] == 0


def test_confirm_expired_reservation_expires_it(client, make_product, reserve, db):
    make_product(stock=5)
    reservation_id = reserve(quantity=2).json()["id"]
    _force_expire(db, reservation_id)

    response = client.post(f"/reservations/{reservation_id}/confirm")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "reservation_expired"
    # Hold released, stock untouched on hand.
    product = client.get("/products/SKU-1").json()
    assert product["stock_on_hand"] == 5
    assert product["stock_reserved"] == 0
    assert (
        db.scalar(
            select(Reservation.status).where(Reservation.id == reservation_id)
        ).value
        == "EXPIRED"
    )


def test_list_reservations_filters(client, make_product, reserve):
    make_product(sku="SKU-1", stock=10)
    make_product(sku="SKU-2", name="Other", stock=10)
    first = reserve(sku="SKU-1", quantity=1, key="k1").json()
    reserve(sku="SKU-2", quantity=1, key="k2")
    client.post(f"/reservations/{first['id']}/confirm")

    confirmed = client.get("/reservations", params={"status": "CONFIRMED"}).json()
    assert confirmed["total"] == 1
    by_sku = client.get("/reservations", params={"sku": "SKU-2"}).json()
    assert by_sku["total"] == 1
    assert by_sku["items"][0]["sku"] == "SKU-2"
