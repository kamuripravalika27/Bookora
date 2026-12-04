"""Application configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    db_path: str = os.getenv("BOOKING_DB_PATH", "booking.db")
    secret_key: str | None = os.getenv("BOOKING_SECRET_KEY") or None
    default_hold_ttl_seconds: int = int(os.getenv("DEFAULT_HOLD_TTL_SECONDS", "120"))
    min_hold_ttl_seconds: int = int(os.getenv("MIN_HOLD_TTL_SECONDS", "1"))
    max_hold_ttl_seconds: int = int(os.getenv("MAX_HOLD_TTL_SECONDS", "900"))
    sweeper_interval_seconds: float = float(os.getenv("SWEEPER_INTERVAL_SECONDS", "1.0"))
    token_ttl_seconds: int = int(os.getenv("TOKEN_TTL_SECONDS", str(86400 * 7)))


def get_settings() -> Settings:
    return Settings()
