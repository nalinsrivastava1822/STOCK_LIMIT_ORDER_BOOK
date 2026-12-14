from __future__ import annotations

import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "orderbook.db"

SUPPORTED_SYMBOLS: tuple[str, ...] = ("AAPL", "MSFT", "GOOGL", "NVDA", "TSLA")

INITIAL_CASH_CENTS: int = 10_000_000  # $100,000.00
INITIAL_SHARES_PER_SYMBOL: int = 100

SESSION_COOKIE_NAME = "lob_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days


def get_db_path() -> Path:
    env_path = os.environ.get("LOB_DB_PATH")
    return Path(env_path) if env_path else DEFAULT_DB_PATH


def get_session_secret() -> str:
    env_secret = os.environ.get("LOB_SESSION_SECRET")
    if env_secret:
        return env_secret
    # Deterministic per-process fallback if not supplied via env
    return _PROCESS_SECRET


_PROCESS_SECRET = secrets.token_hex(32)
