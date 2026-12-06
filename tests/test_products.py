from __future__ import annotations


def test_create_and_get_product(client, make_product):
    created = make_product(stock=10)
    assert created["stock_on_hand"] == 10
    assert created["stock_reserved"] == 0
    assert created["stock_available"] == 10

    fetched = client.get("/products/SKU-1")
    assert fetched.status_code == 200
    assert fetched.json()["sku"] == "SKU-1"


def test_duplicate_sku_is_409(client, make_product):
    make_product()
    response = client.post(
        "/products", json={"sku": "SKU-1", "name": "Other", "initial_stock": 1}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "sku_already_exists"


def test_unknown_product_is_404_structured(client):
    response = client.get("/products/NOPE")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "product_not_found"


def test_restock_increases_available(client, make_product):
    make_product(stock=3)
    response = client.post(
        "/products/SKU-1/restock", json={"quantity": 7, "reason": "delivery"}
    )
    assert response.status_code == 200
    assert response.json()["stock_on_hand"] == 10
    assert response.json()["stock_available"] == 10


def test_list_products_search_and_pagination(client, make_product):
    for i in range(5):
        make_product(sku=f"SKU-{i}", name=f"Widget {i}", stock=i)
    make_product(sku="OTHER-1", name="Gadget", stock=1)

    page = client.get("/products", params={"limit": 2, "offset": 2}).json()
    assert page["total"] == 6
    assert len(page["items"]) == 2
    # Deterministic ordering by SKU (OTHER-1 sorts before SKU-*).
    assert [item["sku"] for item in page["items"]] == ["SKU-1", "SKU-2"]

    search = client.get("/products", params={"search": "gadget"}).json()
    assert search["total"] == 1
    assert search["items"][0]["sku"] == "OTHER-1"


def test_pagination_limit_is_capped(client):
    response = client.get("/products", params={"limit": 1000})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_validation_error_format(client):
    response = client.post(
        "/products", json={"sku": "bad sku!", "name": "X", "initial_stock": -1}
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["details"]


def test_unknown_route_uses_error_format(client):
    response = client.get("/does-not-exist")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_health_is_public(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_api_key_enforced_when_configured(client, make_product, monkeypatch):
    monkeypatch.setenv("API_KEY", "test-secret")
    assert client.get("/products").status_code == 401
    assert client.get("/products", headers={"X-API-Key": "wrong"}).status_code == 401
    ok = client.get("/products", headers={"X-API-Key": "test-secret"})
    assert ok.status_code == 200
    assert client.get("/health").status_code == 200
