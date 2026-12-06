from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.database import Base, get_db, make_engine
from app.main import app


@pytest.fixture()
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path}/test.db")
    Base.metadata.create_all(bind=eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture()
def db(session_factory):
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def client(session_factory):
    def override_get_db():
        session = session_factory()
        try:
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    # No context manager: lifespan (init_db on the default database)
    # must not run in tests; the fixture engine owns the schema.
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture()
def make_product(client):
    def _make(sku="SKU-1", name="Widget", stock=10):
        response = client.post(
            "/products",
            json={"sku": sku, "name": name, "initial_stock": stock},
        )
        assert response.status_code == 201, response.text
        return response.json()

    return _make


@pytest.fixture()
def reserve(client):
    def _reserve(sku="SKU-1", quantity=1, key="key-1", **extra):
        return client.post(
            "/reservations",
            json={"sku": sku, "quantity": quantity, **extra},
            headers={"Idempotency-Key": key},
        )

    return _reserve
