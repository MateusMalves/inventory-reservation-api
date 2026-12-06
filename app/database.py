from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings


@event.listens_for(Engine, "connect")
def _configure_sqlite(dbapi_connection, _record) -> None:
    """SQLite ignores FK constraints unless asked per connection.

    WAL + a busy timeout let concurrent writers queue instead of failing
    instantly with "database is locked" in local/test runs.
    """
    if dbapi_connection.__class__.__module__.startswith("sqlite3"):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()


class Base(DeclarativeBase):
    pass


def make_engine(database_url: str) -> Engine:
    connect_args = (
        {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    )
    return create_engine(database_url, connect_args=connect_args)


engine = make_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(bind=engine) -> None:
    """Prepare the schema.

    PostgreSQL: run Alembic migrations to head (schema evolution is
    migration-driven, never create_all). SQLite (local/tests without
    Docker): metadata create_all for convenience; the same schema is
    available via `alembic upgrade head` and verified by tests.
    """
    from app import models  # noqa: F401  (register tables)

    if bind.dialect.name == "postgresql":
        from pathlib import Path

        from alembic import command
        from alembic.config import Config

        root = Path(__file__).resolve().parent.parent
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.set_main_option("sqlalchemy.url", str(bind.url).replace("%", "%%"))
        command.upgrade(config, "head")
    else:
        Base.metadata.create_all(bind=bind)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    except Exception:
        # A failed request never leaves a half-applied transaction behind.
        db.rollback()
        raise
    finally:
        db.close()
