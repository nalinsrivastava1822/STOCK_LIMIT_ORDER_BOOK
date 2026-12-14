from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    email TEXT,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    cash_cents INTEGER NOT NULL DEFAULT 0 CHECK (cash_cents >= 0),
    reserved_cash_cents INTEGER NOT NULL DEFAULT 0 CHECK (reserved_cash_cents >= 0),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    user_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    shares INTEGER NOT NULL DEFAULT 0 CHECK (shares >= 0),
    reserved_shares INTEGER NOT NULL DEFAULT 0 CHECK (reserved_shares >= 0),
    PRIMARY KEY (user_id, symbol),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seq INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    order_type TEXT NOT NULL CHECK (order_type IN ('LIMIT', 'MARKET', 'STOP_LIMIT')),
    price_cents INTEGER CHECK (price_cents IS NULL OR price_cents > 0),
    stop_price_cents INTEGER CHECK (stop_price_cents IS NULL OR stop_price_cents > 0),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    disclosed_qty INTEGER CHECK (disclosed_qty IS NULL OR disclosed_qty > 0),
    filled_qty INTEGER NOT NULL DEFAULT 0 CHECK (filled_qty >= 0),
    remaining_qty INTEGER NOT NULL CHECK (remaining_qty >= 0),
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'PARTIAL', 'STOP_PENDING', 'FILLED', 'CANCELLED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_orders_symbol_status ON orders(symbol, status, seq);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    buy_order_id INTEGER NOT NULL,
    sell_order_id INTEGER NOT NULL,
    buyer_id INTEGER NOT NULL,
    seller_id INTEGER NOT NULL,
    price_cents INTEGER NOT NULL CHECK (price_cents > 0),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    executed_at TEXT NOT NULL,
    FOREIGN KEY (buy_order_id) REFERENCES orders(id),
    FOREIGN KEY (sell_order_id) REFERENCES orders(id),
    FOREIGN KEY (buyer_id) REFERENCES users(id),
    FOREIGN KEY (seller_id) REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_trades_symbol_time ON trades(symbol, id DESC);
"""


def get_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)

    # Non-destructive column migration for pre-existing local SQLite databases
    user_cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
    if "email" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
    if "is_admin" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")

    order_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='orders'"
    ).fetchone()
    if order_row and "STOP_LIMIT" not in (order_row["sql"] or ""):
        # Rebuild orders table safely if upgrading from an older schema without STOP_LIMIT
        conn.executescript(
            """
            PRAGMA foreign_keys = OFF;
            CREATE TABLE orders_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                seq INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
                order_type TEXT NOT NULL CHECK (order_type IN ('LIMIT', 'MARKET', 'STOP_LIMIT')),
                price_cents INTEGER CHECK (price_cents IS NULL OR price_cents > 0),
                stop_price_cents INTEGER CHECK (stop_price_cents IS NULL OR stop_price_cents > 0),
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                disclosed_qty INTEGER CHECK (disclosed_qty IS NULL OR disclosed_qty > 0),
                filled_qty INTEGER NOT NULL DEFAULT 0 CHECK (filled_qty >= 0),
                remaining_qty INTEGER NOT NULL CHECK (remaining_qty >= 0),
                status TEXT NOT NULL CHECK (status IN ('OPEN', 'PARTIAL', 'STOP_PENDING', 'FILLED', 'CANCELLED')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            INSERT INTO orders_v2 (
                id, seq, user_id, symbol, side, order_type, price_cents,
                quantity, filled_qty, remaining_qty, status, created_at, updated_at
            )
            SELECT id, seq, user_id, symbol, side, order_type, price_cents,
                   quantity, filled_qty, remaining_qty, status, created_at, updated_at
            FROM orders;
            DROP TABLE orders;
            ALTER TABLE orders_v2 RENAME TO orders;
            CREATE INDEX IF NOT EXISTS idx_orders_symbol_status ON orders(symbol, status, seq);
            CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, created_at DESC);
            PRAGMA foreign_keys = ON;
            """
        )

    conn.commit()
