"""Portfolio-grade API key auth.

A single shared API key from the environment (X-API-Key header), enough
to demonstrate the boundary. When API_KEY is unset (local SQLite
quickstart) auth is disabled; any shared deployment must set it.
/health stays public for container healthchecks.
"""

from __future__ import annotations

import os
import secrets

from fastapi import Header

from app.errors import ApiError


def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    expected = os.environ.get("API_KEY", "")
    if not expected:
        return  # local quickstart only; documented in README/.env.example
    if not x_api_key or not secrets.compare_digest(x_api_key, expected):
        raise ApiError(401, "unauthorized", "missing or invalid API key")
