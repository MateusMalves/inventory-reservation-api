from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    # SQLite by default so the project runs/tests without Docker.
    # Docker Compose sets DATABASE_URL to PostgreSQL.
    database_url: str = os.environ.get(
        "DATABASE_URL", "sqlite:///./inventory_reservation.db"
    )
    default_ttl_seconds: int = int(os.environ.get("RESERVATION_TTL_SECONDS", "900"))


settings = Settings()
