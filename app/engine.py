from __future__ import annotations

import heapq
import sqlite3
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.auth import hash_password, verify_password
from app.config import INITIAL_CASH_CENTS, INITIAL_SHARES_PER_SYMBOL, SUPPORTED_SYMBOLS


class ExchangeError(Exception):
    """Base domain error for exchange operations."""


class ValidationError(ExchangeError):
    """Invalid input or business rule violation."""


class AuthenticationError(ExchangeError):
    """Authentication failure."""


class NotFoundError(ExchangeError):
    """Requested resource does not exist."""


class ForbiddenError(ExchangeError):
    """Caller does not own the requested resource."""


@dataclass
class OrderEntry:
    id: int
    seq: int
    user_id: int
    symbol: str
    side: str
    order_type: str
    price_cents: int | None
    quantity: int
    filled_qty: int
    remaining_qty: int
    status: str
    created_at: str
    updated_at: str
    stop_price_cents: int | None = None
    disclosed_qty: int | None = None

    def visible_qty(self) -> int:
        if self.disclosed_qty is None:
            return self.remaining_qty
        return min(self.remaining_qty, self.disclosed_qty)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "seq": self.seq,
            "user_id": self.user_id,
            "symbol": self.symbol,
            "side": self.side,
            "order_type": self.order_type,
            "price": round(self.price_cents / 100, 2) if self.price_cents is not None else None,
            "price_cents": self.price_cents,
            "stop_price": round(self.stop_price_cents / 100, 2) if self.stop_price_cents is not None else None,
            "stop_price_cents": self.stop_price_cents,
            "quantity": self.quantity,
            "disclosed_qty": self.disclosed_qty,
            "visible_qty": self.visible_qty(),
            "filled_qty": self.filled_qty,
            "remaining_qty": self.remaining_qty,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SymbolOrderBook:
    """In-memory price-time priority limit order book for a single symbol."""

    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        self.bids: dict[int, deque[OrderEntry]] = {}
        self.asks: dict[int, deque[OrderEntry]] = {}
        self._bid_heap: list[int] = []  # stores -price_cents
        self._ask_heap: list[int] = []  # stores +price_cents
        self.orders: dict[int, OrderEntry] = {}
        self.stop_orders: dict[int, OrderEntry] = {}

    def add_stop_order(self, order: OrderEntry) -> None:
        self.stop_orders[order.id] = order

    def remove_stop_order(self, order_id: int) -> OrderEntry | None:
        return self.stop_orders.pop(order_id, None)

    def add_resting(self, order: OrderEntry) -> None:
        assert order.price_cents is not None and order.remaining_qty > 0
        self.orders[order.id] = order
        if order.side == "BUY":
            if order.price_cents not in self.bids:
                self.bids[order.price_cents] = deque()
                heapq.heappush(self._bid_heap, -order.price_cents)
            self.bids[order.price_cents].append(order)
        else:
            if order.price_cents not in self.asks:
                self.asks[order.price_cents] = deque()
                heapq.heappush(self._ask_heap, order.price_cents)
            self.asks[order.price_cents].append(order)

    def remove_resting(self, order_id: int) -> OrderEntry | None:
        order = self.orders.pop(order_id, None)
        if order is None or order.price_cents is None:
            return None
        levels = self.bids if order.side == "BUY" else self.asks
        level_queue = levels.get(order.price_cents)
        if level_queue is not None:
            for idx, item in enumerate(level_queue):
                if item.id == order_id:
                    del level_queue[idx]
                    break
            if not level_queue:
                del levels[order.price_cents]
        return order

    def best_bid_price(self) -> int | None:
        while self._bid_heap:
            price = -self._bid_heap[0]
            q = self.bids.get(price)
            if q:
                return price
            heapq.heappop(self._bid_heap)
        return None

    def best_ask_price(self) -> int | None:
        while self._ask_heap:
            price = self._ask_heap[0]
            q = self.asks.get(price)
            if q:
                return price
            heapq.heappop(self._ask_heap)
        return None

    def snapshot(self, depth: int = 15) -> dict[str, Any]:
        bid_prices = sorted(self.bids.keys(), reverse=True)[:depth]
        ask_prices = sorted(self.asks.keys())[:depth]

        bids_out = [
            {
                "price_cents": p,
                "price": round(p / 100, 2),
                "quantity": sum(o.visible_qty() for o in self.bids[p]),
                "order_count": len(self.bids[p]),
            }
            for p in bid_prices
        ]
        asks_out = [
            {
                "price_cents": p,
                "price": round(p / 100, 2),
                "quantity": sum(o.visible_qty() for o in self.asks[p]),
                "order_count": len(self.asks[p]),
            }
            for p in ask_prices
        ]

        best_bid = bid_prices[0] if bid_prices else None
        best_ask = ask_prices[0] if ask_prices else None
        spread_cents = (best_ask - best_bid) if (best_bid is not None and best_ask is not None) else None

        return {
            "symbol": self.symbol,
            "bids": bids_out,
            "asks": asks_out,
            "best_bid": round(best_bid / 100, 2) if best_bid is not None else None,
            "best_ask": round(best_ask / 100, 2) if best_ask is not None else None,
            "spread": round(spread_cents / 100, 2) if spread_cents is not None else None,
        }


class ExchangeService:
    """Thread-safe matching engine backed by SQLite persistence."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._lock = threading.RLock()
        self.books: dict[str, SymbolOrderBook] = {sym: SymbolOrderBook(sym) for sym in SUPPORTED_SYMBOLS}
        self._next_seq = 1
        self._load_open_orders()

    def _row_to_order(self, r: sqlite3.Row) -> OrderEntry:
        return OrderEntry(
            id=r["id"],
            seq=r["seq"],
            user_id=r["user_id"],
            symbol=r["symbol"],
            side=r["side"],
            order_type=r["order_type"],
            price_cents=r["price_cents"],
            stop_price_cents=r["stop_price_cents"],
            quantity=r["quantity"],
            disclosed_qty=r["disclosed_qty"],
            filled_qty=r["filled_qty"],
            remaining_qty=r["remaining_qty"],
            status=r["status"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    def _load_open_orders(self) -> None:
        with self._lock:
            row = self.conn.execute("SELECT COALESCE(MAX(seq), 0) AS max_seq FROM orders").fetchone()
            self._next_seq = int(row["max_seq"]) + 1

            for sym in SUPPORTED_SYMBOLS:
                self.books[sym] = SymbolOrderBook(sym)

            rows = self.conn.execute(
                """
                SELECT id, seq, user_id, symbol, side, order_type, price_cents, stop_price_cents,
                       quantity, disclosed_qty, filled_qty, remaining_qty, status, created_at, updated_at
                FROM orders
                WHERE status IN ('OPEN', 'PARTIAL', 'STOP_PENDING') AND remaining_qty > 0
                ORDER BY seq ASC
                """
            ).fetchall()
            for r in rows:
                if r["symbol"] in self.books:
                    entry = self._row_to_order(r)
                    if entry.status == "STOP_PENDING":
                        self.books[r["symbol"]].add_stop_order(entry)
                    else:
                        self.books[r["symbol"]].add_resting(entry)

    def _reload_symbol(self, symbol: str) -> None:
        book = SymbolOrderBook(symbol)
        rows = self.conn.execute(
            """
            SELECT id, seq, user_id, symbol, side, order_type, price_cents, stop_price_cents,
                   quantity, disclosed_qty, filled_qty, remaining_qty, status, created_at, updated_at
            FROM orders
            WHERE symbol = ? AND status IN ('OPEN', 'PARTIAL', 'STOP_PENDING') AND remaining_qty > 0
            ORDER BY seq ASC
            """,
            (symbol,),
        ).fetchall()
        for r in rows:
            entry = self._row_to_order(r)
            if entry.status == "STOP_PENDING":
                book.add_stop_order(entry)
            else:
                book.add_resting(entry)
        self.books[symbol] = book

    def _validate_symbol(self, symbol: str) -> str:
        sym = symbol.strip().upper()
        if sym not in self.books:
            raise ValidationError(f"Unsupported symbol '{symbol}'. Supported: {', '.join(SUPPORTED_SYMBOLS)}.")
        return sym

    def register_user(
        self,
        username: str,
        password: str,
        email: str | None = None,
        is_admin: bool | None = None,
        cash_cents: int | None = None,
    ) -> dict[str, Any]:
        clean_user = username.strip()
        if len(clean_user) < 3 or len(clean_user) > 32 or not clean_user.replace("_", "").replace("-", "").isalnum():
            raise ValidationError("Username must be 3-32 characters (letters, numbers, '_' or '-').")
        if len(password) < 8:
            raise ValidationError("Password must be at least 8 characters long.")
        clean_email = email.strip() if email else None
        starting_cash = INITIAL_CASH_CENTS if cash_cents is None else max(0, int(cash_cents))

        pw_hash = hash_password(password)
        now = _now_iso()

        with self._lock:
            existing = self.conn.execute(
                "SELECT id FROM users WHERE username = ?", (clean_user,)
            ).fetchone()
            if existing is not None:
                raise ValidationError("Username is already registered.")

            if is_admin is None:
                total_users = int(self.conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"])
                admin_flag = 1 if total_users == 0 else 0
            else:
                admin_flag = 1 if is_admin else 0

            try:
                cur = self.conn.execute(
                    """
                    INSERT INTO users (username, email, password_hash, is_admin, cash_cents, reserved_cash_cents, created_at)
                    VALUES (?, ?, ?, ?, ?, 0, ?)
                    """,
                    (clean_user, clean_email, pw_hash, admin_flag, starting_cash, now),
                )
                user_id = int(cur.lastrowid)
                for sym in SUPPORTED_SYMBOLS:
                    self.conn.execute(
                        "INSERT INTO positions (user_id, symbol, shares, reserved_shares) VALUES (?, ?, ?, 0)",
                        (user_id, sym, INITIAL_SHARES_PER_SYMBOL),
                    )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

        return self.get_user_portfolio(user_id)

    def authenticate_user(self, username: str, password: str) -> dict[str, Any]:
        clean_user = username.strip()
        with self._lock:
            row = self.conn.execute(
                "SELECT id, username, password_hash FROM users WHERE username = ?",
                (clean_user,),
            ).fetchone()
        if row is None or not verify_password(password, row["password_hash"]):
            raise AuthenticationError("Invalid username or password.")
        return self.get_user_portfolio(int(row["id"]))

    def find_user_by_username(self, username: str) -> dict[str, Any] | None:
        clean_user = username.strip()
        with self._lock:
            row = self.conn.execute(
                "SELECT id, username, email, is_admin FROM users WHERE username = ?",
                (clean_user,),
            ).fetchone()
        return dict(row) if row else None

    def change_password(self, user_id: int, current_password: str, new_password: str) -> None:
        if len(new_password) < 8:
            raise ValidationError("New password must be at least 8 characters long.")
        with self._lock:
            row = self.conn.execute(
                "SELECT id, password_hash FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("User not found.")
            if not verify_password(current_password, row["password_hash"]):
                raise AuthenticationError("Current password is incorrect.")
            self.conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (hash_password(new_password), user_id),
            )
            self.conn.commit()

    def reset_password_for_user(self, user_id: int, new_password: str) -> None:
        if len(new_password) < 8:
            raise ValidationError("New password must be at least 8 characters long.")
        with self._lock:
            row = self.conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise NotFoundError("User not found.")
            self.conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (hash_password(new_password), user_id),
            )
            self.conn.commit()

    def list_all_users(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT u.id, u.username, u.email, u.is_admin, u.cash_cents, u.reserved_cash_cents, u.created_at,
                       (SELECT COUNT(*) FROM orders o WHERE o.user_id = u.id AND o.status IN ('OPEN', 'PARTIAL', 'STOP_PENDING')) AS active_orders
                FROM users u
                ORDER BY u.id ASC
                """
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "username": r["username"],
                "email": r["email"],
                "is_admin": bool(r["is_admin"]),
                "cash": round(int(r["cash_cents"]) / 100, 2),
                "reserved_cash": round(int(r["reserved_cash_cents"]) / 100, 2),
                "active_orders": int(r["active_orders"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def list_all_orders(self, symbol: str | None = None, limit: int = 250) -> list[dict[str, Any]]:
        with self._lock:
            if symbol is not None:
                sym = self._validate_symbol(symbol)
                rows = self.conn.execute(
                    """
                    SELECT o.id, o.seq, o.user_id, u.username, o.symbol, o.side, o.order_type,
                           o.price_cents, o.stop_price_cents, o.quantity, o.disclosed_qty,
                           o.filled_qty, o.remaining_qty, o.status, o.created_at, o.updated_at
                    FROM orders o
                    JOIN users u ON u.id = o.user_id
                    WHERE o.symbol = ?
                    ORDER BY o.id DESC
                    LIMIT ?
                    """,
                    (sym, limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    """
                    SELECT o.id, o.seq, o.user_id, u.username, o.symbol, o.side, o.order_type,
                           o.price_cents, o.stop_price_cents, o.quantity, o.disclosed_qty,
                           o.filled_qty, o.remaining_qty, o.status, o.created_at, o.updated_at
                    FROM orders o
                    JOIN users u ON u.id = o.user_id
                    ORDER BY o.id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        out = []
        for r in rows:
            d = self._row_to_order(r).to_dict()
            d["username"] = r["username"]
            out.append(d)
        return out

    def bulk_create_users(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        created: list[str] = []
        skipped: list[dict[str, str]] = []
        for idx, item in enumerate(rows, start=1):
            uname = str(item.get("username") or "").strip()
            pwd = str(item.get("password") or "")
            email = str(item.get("email") or "").strip() or None
            raw_admin = str(item.get("is_admin") or "").strip().lower()
            is_admin = raw_admin in {"1", "true", "yes"}
            raw_cash = item.get("cash")
            cash_cents: int | None = None
            if raw_cash is not None and str(raw_cash).strip() != "":
                try:
                    cash_cents = int(round(float(str(raw_cash).strip()) * 100))
                except ValueError:
                    skipped.append({"row": str(idx), "username": uname, "reason": "Invalid cash value"})
                    continue
            try:
                self.register_user(
                    username=uname,
                    password=pwd,
                    email=email,
                    is_admin=is_admin,
                    cash_cents=cash_cents,
                )
                created.append(uname)
            except ExchangeError as exc:
                skipped.append({"row": str(idx), "username": uname, "reason": str(exc)})
        return {"created": created, "skipped": skipped}

    def bulk_delete_users(self, usernames: list[str], acting_admin_id: int) -> dict[str, Any]:
        deleted: list[str] = []
        skipped: list[dict[str, str]] = []
        with self._lock:
            for raw_name in usernames:
                uname = raw_name.strip()
                if not uname:
                    continue
                row = self.conn.execute(
                    "SELECT id, username FROM users WHERE username = ?", (uname,)
                ).fetchone()
                if row is None:
                    skipped.append({"username": uname, "reason": "User not found"})
                    continue
                uid = int(row["id"])
                if uid == acting_admin_id:
                    skipped.append({"username": uname, "reason": "Cannot delete current admin account"})
                    continue

                # Cancel any active or stop orders cleanly before deleting user
                active_orders = self.conn.execute(
                    "SELECT id FROM orders WHERE user_id = ? AND status IN ('OPEN', 'PARTIAL', 'STOP_PENDING')",
                    (uid,),
                ).fetchall()
                for ord_row in active_orders:
                    self.cancel_order(uid, int(ord_row["id"]))

                self.conn.execute("DELETE FROM users WHERE id = ?", (uid,))
                self.conn.commit()
                deleted.append(row["username"])
        return {"deleted": deleted, "skipped": skipped}

    def get_user_portfolio(self, user_id: int) -> dict[str, Any]:
        with self._lock:
            user = self.conn.execute(
                "SELECT id, username, email, is_admin, cash_cents, reserved_cash_cents, created_at FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if user is None:
                raise NotFoundError("User not found.")

            pos_rows = self.conn.execute(
                "SELECT symbol, shares, reserved_shares FROM positions WHERE user_id = ? ORDER BY symbol",
                (user_id,),
            ).fetchall()

        cash_cents = int(user["cash_cents"])
        reserved_cash_cents = int(user["reserved_cash_cents"])
        return {
            "id": int(user["id"]),
            "username": user["username"],
            "email": user["email"],
            "is_admin": bool(user["is_admin"]),
            "cash_cents": cash_cents,
            "reserved_cash_cents": reserved_cash_cents,
            "available_cash_cents": cash_cents - reserved_cash_cents,
            "cash": round(cash_cents / 100, 2),
            "reserved_cash": round(reserved_cash_cents / 100, 2),
            "available_cash": round((cash_cents - reserved_cash_cents) / 100, 2),
            "positions": [
                {
                    "symbol": r["symbol"],
                    "shares": int(r["shares"]),
                    "reserved_shares": int(r["reserved_shares"]),
                    "available_shares": int(r["shares"]) - int(r["reserved_shares"]),
                }
                for r in pos_rows
            ],
        }

    def get_order_book(self, symbol: str, depth: int = 15) -> dict[str, Any]:
        sym = self._validate_symbol(symbol)
        with self._lock:
            snap = self.books[sym].snapshot(depth=depth)
            last_trade = self.conn.execute(
                """
                SELECT price_cents, quantity, executed_at
                FROM trades
                WHERE symbol = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (sym,),
            ).fetchone()
            snap["last_price"] = round(last_trade["price_cents"] / 100, 2) if last_trade else None
            snap["last_trade_at"] = last_trade["executed_at"] if last_trade else None
            return snap

    def get_recent_trades(self, symbol: str, limit: int = 50) -> list[dict[str, Any]]:
        sym = self._validate_symbol(symbol)
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT t.id, t.symbol, t.buy_order_id, t.sell_order_id,
                       t.buyer_id, t.seller_id, t.price_cents, t.quantity, t.executed_at
                FROM trades t
                WHERE t.symbol = ?
                ORDER BY t.id DESC
                LIMIT ?
                """,
                (sym, limit),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "symbol": r["symbol"],
                "buy_order_id": int(r["buy_order_id"]),
                "sell_order_id": int(r["sell_order_id"]),
                "price_cents": int(r["price_cents"]),
                "price": round(int(r["price_cents"]) / 100, 2),
                "quantity": int(r["quantity"]),
                "executed_at": r["executed_at"],
            }
            for r in rows
        ]

    def get_user_orders(self, user_id: int, symbol: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            if symbol is not None:
                sym = self._validate_symbol(symbol)
                rows = self.conn.execute(
                    """
                    SELECT id, seq, user_id, symbol, side, order_type, price_cents, stop_price_cents,
                           quantity, disclosed_qty, filled_qty, remaining_qty, status, created_at, updated_at
                    FROM orders
                    WHERE user_id = ? AND symbol = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (user_id, sym, limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    """
                    SELECT id, seq, user_id, symbol, side, order_type, price_cents, stop_price_cents,
                           quantity, disclosed_qty, filled_qty, remaining_qty, status, created_at, updated_at
                    FROM orders
                    WHERE user_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (user_id, limit),
                ).fetchall()

        return [self._row_to_order(r).to_dict() for r in rows]

    def place_order(
        self,
        user_id: int,
        symbol: str,
        side: str,
        order_type: str,
        quantity: int,
        price_cents: int | None = None,
        stop_price_cents: int | None = None,
        disclosed_qty: int | None = None,
    ) -> dict[str, Any]:
        sym = self._validate_symbol(symbol)
        clean_side = side.strip().upper()
        clean_type = order_type.strip().upper()

        if clean_side not in ("BUY", "SELL"):
            raise ValidationError("Side must be BUY or SELL.")
        if clean_type not in ("LIMIT", "MARKET", "STOP_LIMIT"):
            raise ValidationError("Order type must be LIMIT, MARKET, or STOP_LIMIT.")
        if quantity <= 0:
            raise ValidationError("Quantity must be a positive integer.")

        if clean_type in ("LIMIT", "STOP_LIMIT"):
            if price_cents is None or price_cents <= 0:
                raise ValidationError(f"{clean_type} orders require a positive limit price.")
            if disclosed_qty is not None and (disclosed_qty <= 0 or disclosed_qty > quantity):
                raise ValidationError("Disclosed quantity must be between 1 and total order quantity.")
        else:
            price_cents = None
            disclosed_qty = None

        if clean_type == "STOP_LIMIT":
            if stop_price_cents is None or stop_price_cents <= 0:
                raise ValidationError("STOP_LIMIT orders require a positive stop trigger price.")
        else:
            stop_price_cents = None

        with self._lock:
            book = self.books[sym]
            user_row = self.conn.execute(
                "SELECT cash_cents, reserved_cash_cents FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if user_row is None:
                raise NotFoundError("User not found.")

            pos_row = self.conn.execute(
                "SELECT shares, reserved_shares FROM positions WHERE user_id = ? AND symbol = ?",
                (user_id, sym),
            ).fetchone()
            avail_cash = int(user_row["cash_cents"]) - int(user_row["reserved_cash_cents"])
            avail_shares = int(pos_row["shares"]) - int(pos_row["reserved_shares"]) if pos_row else 0

            if clean_type in ("LIMIT", "STOP_LIMIT"):
                assert price_cents is not None
                if clean_side == "BUY":
                    needed_cash = price_cents * quantity
                    if avail_cash < needed_cash:
                        raise ValidationError(
                            f"Insufficient available cash (${avail_cash / 100:.2f} available, ${needed_cash / 100:.2f} required)."
                        )
                else:
                    if avail_shares < quantity:
                        raise ValidationError(
                            f"Insufficient available {sym} shares ({avail_shares} available, {quantity} required)."
                        )
            else:
                # Market order pre-flight liquidity & affordability check
                if clean_side == "BUY":
                    best_ask = book.best_ask_price()
                    if best_ask is None:
                        raise ValidationError(f"No ask liquidity available for market BUY on {sym}.")
                    if avail_cash < best_ask:
                        raise ValidationError(
                            f"Insufficient available cash (${avail_cash / 100:.2f}) for best ask (${best_ask / 100:.2f})."
                        )
                else:
                    if avail_shares < quantity:
                        raise ValidationError(
                            f"Insufficient available {sym} shares ({avail_shares} available, {quantity} required)."
                        )
                    if book.best_bid_price() is None:
                        raise ValidationError(f"No bid liquidity available for market SELL on {sym}.")

            now = _now_iso()
            seq = self._next_seq
            self._next_seq += 1

            try:
                # Reserve funds/shares for LIMIT and STOP_LIMIT orders up front
                if clean_type in ("LIMIT", "STOP_LIMIT"):
                    assert price_cents is not None
                    if clean_side == "BUY":
                        self.conn.execute(
                            "UPDATE users SET reserved_cash_cents = reserved_cash_cents + ? WHERE id = ?",
                            (price_cents * quantity, user_id),
                        )
                    else:
                        self.conn.execute(
                            "UPDATE positions SET reserved_shares = reserved_shares + ? WHERE user_id = ? AND symbol = ?",
                            (quantity, user_id, sym),
                        )

                initial_status = "STOP_PENDING" if clean_type == "STOP_LIMIT" else "OPEN"
                cur = self.conn.execute(
                    """
                    INSERT INTO orders (
                        seq, user_id, symbol, side, order_type, price_cents, stop_price_cents,
                        quantity, disclosed_qty, filled_qty, remaining_qty, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (
                        seq,
                        user_id,
                        sym,
                        clean_side,
                        clean_type,
                        price_cents,
                        stop_price_cents,
                        quantity,
                        disclosed_qty,
                        quantity,
                        initial_status,
                        now,
                        now,
                    ),
                )
                order_id = int(cur.lastrowid)
                order = OrderEntry(
                    id=order_id,
                    seq=seq,
                    user_id=user_id,
                    symbol=sym,
                    side=clean_side,
                    order_type=clean_type,
                    price_cents=price_cents,
                    stop_price_cents=stop_price_cents,
                    quantity=quantity,
                    disclosed_qty=disclosed_qty,
                    filled_qty=0,
                    remaining_qty=quantity,
                    status=initial_status,
                    created_at=now,
                    updated_at=now,
                )

                trades: list[dict[str, Any]] = []
                if clean_type == "STOP_LIMIT":
                    assert stop_price_cents is not None
                    last_row = self.conn.execute(
                        "SELECT price_cents FROM trades WHERE symbol = ? ORDER BY id DESC LIMIT 1",
                        (sym,),
                    ).fetchone()
                    last_px = int(last_row["price_cents"]) if last_row else None
                    already_triggered = last_px is not None and (
                        (clean_side == "BUY" and last_px >= stop_price_cents)
                        or (clean_side == "SELL" and last_px <= stop_price_cents)
                    )
                    if already_triggered:
                        order.order_type = "LIMIT"
                        order.status = "OPEN"
                        self.conn.execute(
                            "UPDATE orders SET order_type = 'LIMIT', status = 'OPEN' WHERE id = ?",
                            (order.id,),
                        )
                        trades = self._match_with_stops(book, order, now)
                    else:
                        book.add_stop_order(order)
                else:
                    trades = self._match_with_stops(book, order, now)

                self.conn.commit()
            except Exception:
                self.conn.rollback()
                self._reload_symbol(sym)
                raise

            return {"order": order.to_dict(), "trades": trades}

    def _match_with_stops(self, book: SymbolOrderBook, incoming: OrderEntry, now: str) -> list[dict[str, Any]]:
        all_trades = self._match_order(book, incoming, now)
        idx = 0
        while idx < len(all_trades):
            exec_px = int(all_trades[idx]["price_cents"])
            idx += 1
            triggered = [
                so
                for so in sorted(book.stop_orders.values(), key=lambda o: o.seq)
                if so.stop_price_cents is not None
                and (
                    (so.side == "BUY" and exec_px >= so.stop_price_cents)
                    or (so.side == "SELL" and exec_px <= so.stop_price_cents)
                )
            ]
            for stop_order in triggered:
                book.remove_stop_order(stop_order.id)
                stop_order.order_type = "LIMIT"
                stop_order.status = "OPEN"
                stop_order.updated_at = now
                self.conn.execute(
                    "UPDATE orders SET order_type = 'LIMIT', status = 'OPEN', updated_at = ? WHERE id = ?",
                    (now, stop_order.id),
                )
                more_trades = self._match_order(book, stop_order, now)
                all_trades.extend(more_trades)
        return all_trades

    def _match_order(self, book: SymbolOrderBook, incoming: OrderEntry, now: str) -> list[dict[str, Any]]:
        executed_trades: list[dict[str, Any]] = []

        if incoming.side == "BUY":
            while incoming.remaining_qty > 0:
                best_ask = book.best_ask_price()
                if best_ask is None:
                    break
                if incoming.order_type == "LIMIT":
                    assert incoming.price_cents is not None
                    if best_ask > incoming.price_cents:
                        break

                ask_queue = book.asks[best_ask]
                while ask_queue and incoming.remaining_qty > 0:
                    resting = ask_queue[0]
                    max_qty = min(incoming.remaining_qty, resting.remaining_qty)

                    if incoming.order_type == "MARKET":
                        buyer_row = self.conn.execute(
                            "SELECT cash_cents, reserved_cash_cents FROM users WHERE id = ?",
                            (incoming.user_id,),
                        ).fetchone()
                        avail_cash = int(buyer_row["cash_cents"]) - int(buyer_row["reserved_cash_cents"])
                        affordable = avail_cash // best_ask
                        if affordable <= 0:
                            # Cannot afford any more shares at this ask level
                            max_qty = 0
                        else:
                            max_qty = min(max_qty, affordable)

                    if max_qty <= 0:
                        # Stop matching market buy when cash is exhausted
                        break

                    trade = self._execute_fill(
                        book=book,
                        buy_order=incoming,
                        sell_order=resting,
                        exec_price_cents=best_ask,
                        fill_qty=max_qty,
                        incoming_side="BUY",
                        now=now,
                    )
                    executed_trades.append(trade)
                else:
                    # ask_queue exhausted or incoming filled; continue outer loop
                    continue
                # Hit max_qty == 0 (cash exhausted on market buy)
                break
        else:
            # SELL
            while incoming.remaining_qty > 0:
                best_bid = book.best_bid_price()
                if best_bid is None:
                    break
                if incoming.order_type == "LIMIT":
                    assert incoming.price_cents is not None
                    if best_bid < incoming.price_cents:
                        break

                bid_queue = book.bids[best_bid]
                while bid_queue and incoming.remaining_qty > 0:
                    resting = bid_queue[0]
                    fill_qty = min(incoming.remaining_qty, resting.remaining_qty)
                    trade = self._execute_fill(
                        book=book,
                        buy_order=resting,
                        sell_order=incoming,
                        exec_price_cents=best_bid,
                        fill_qty=fill_qty,
                        incoming_side="SELL",
                        now=now,
                    )
                    executed_trades.append(trade)

        # Finalize incoming order state
        if incoming.remaining_qty == 0:
            incoming.status = "FILLED"
        elif incoming.order_type == "MARKET":
            # Market orders never rest on the book; unfilled remainder is cancelled
            incoming.remaining_qty = 0
            incoming.status = "CANCELLED"
        else:
            incoming.status = "PARTIAL" if incoming.filled_qty > 0 else "OPEN"
            book.add_resting(incoming)

        incoming.updated_at = now
        self.conn.execute(
            """
            UPDATE orders
            SET filled_qty = ?, remaining_qty = ?, status = ?, updated_at = ?
            WHERE id = ?
            """,
            (incoming.filled_qty, incoming.remaining_qty, incoming.status, now, incoming.id),
        )
        return executed_trades

    def _execute_fill(
        self,
        book: SymbolOrderBook,
        buy_order: OrderEntry,
        sell_order: OrderEntry,
        exec_price_cents: int,
        fill_qty: int,
        incoming_side: str,
        now: str,
    ) -> dict[str, Any]:
        trade_value = exec_price_cents * fill_qty

        # Update buyer cash & shares
        if buy_order.order_type == "LIMIT":
            assert buy_order.price_cents is not None
            buy_release = buy_order.price_cents * fill_qty
            self.conn.execute(
                """
                UPDATE users
                SET cash_cents = cash_cents - ?,
                    reserved_cash_cents = reserved_cash_cents - ?
                WHERE id = ?
                """,
                (trade_value, buy_release, buy_order.user_id),
            )
        else:
            self.conn.execute(
                "UPDATE users SET cash_cents = cash_cents - ? WHERE id = ?",
                (trade_value, buy_order.user_id),
            )

        self.conn.execute(
            """
            INSERT INTO positions (user_id, symbol, shares, reserved_shares)
            VALUES (?, ?, ?, 0)
            ON CONFLICT(user_id, symbol) DO UPDATE SET shares = shares + excluded.shares
            """,
            (buy_order.user_id, book.symbol, fill_qty),
        )

        # Update seller cash & shares
        self.conn.execute(
            "UPDATE users SET cash_cents = cash_cents + ? WHERE id = ?",
            (trade_value, sell_order.user_id),
        )
        if sell_order.order_type == "LIMIT":
            self.conn.execute(
                """
                UPDATE positions
                SET shares = shares - ?, reserved_shares = reserved_shares - ?
                WHERE user_id = ? AND symbol = ?
                """,
                (fill_qty, fill_qty, sell_order.user_id, book.symbol),
            )
        else:
            self.conn.execute(
                "UPDATE positions SET shares = shares - ? WHERE user_id = ? AND symbol = ?",
                (fill_qty, sell_order.user_id, book.symbol),
            )

        # Update both orders' fill counters
        buy_order.filled_qty += fill_qty
        buy_order.remaining_qty -= fill_qty
        sell_order.filled_qty += fill_qty
        sell_order.remaining_qty -= fill_qty

        resting = sell_order if incoming_side == "BUY" else buy_order
        resting.status = "FILLED" if resting.remaining_qty == 0 else "PARTIAL"
        resting.updated_at = now
        if resting.remaining_qty == 0:
            book.remove_resting(resting.id)

        self.conn.execute(
            "UPDATE orders SET filled_qty = ?, remaining_qty = ?, status = ?, updated_at = ? WHERE id = ?",
            (resting.filled_qty, resting.remaining_qty, resting.status, now, resting.id),
        )

        cur = self.conn.execute(
            """
            INSERT INTO trades (
                symbol, buy_order_id, sell_order_id, buyer_id, seller_id,
                price_cents, quantity, executed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                book.symbol,
                buy_order.id,
                sell_order.id,
                buy_order.user_id,
                sell_order.user_id,
                exec_price_cents,
                fill_qty,
                now,
            ),
        )
        trade_id = int(cur.lastrowid)
        return {
            "id": trade_id,
            "symbol": book.symbol,
            "buy_order_id": buy_order.id,
            "sell_order_id": sell_order.id,
            "price_cents": exec_price_cents,
            "price": round(exec_price_cents / 100, 2),
            "quantity": fill_qty,
            "executed_at": now,
        }

    def cancel_order(self, user_id: int, order_id: int) -> dict[str, Any]:
        with self._lock:
            row = self.conn.execute(
                """
                SELECT id, seq, user_id, symbol, side, order_type, price_cents, stop_price_cents,
                       quantity, disclosed_qty, filled_qty, remaining_qty, status, created_at, updated_at
                FROM orders WHERE id = ?
                """,
                (order_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("Order not found.")
            if int(row["user_id"]) != user_id:
                raise ForbiddenError("You can only cancel your own orders.")
            if row["status"] not in ("OPEN", "PARTIAL", "STOP_PENDING"):
                raise ValidationError(f"Cannot cancel an order with status {row['status']}.")

            sym = row["symbol"]
            book = self.books[sym]
            now = _now_iso()
            rem_qty = int(row["remaining_qty"])

            try:
                if row["side"] == "BUY":
                    release_cents = int(row["price_cents"]) * rem_qty
                    self.conn.execute(
                        "UPDATE users SET reserved_cash_cents = reserved_cash_cents - ? WHERE id = ?",
                        (release_cents, user_id),
                    )
                else:
                    self.conn.execute(
                        "UPDATE positions SET reserved_shares = reserved_shares - ? WHERE user_id = ? AND symbol = ?",
                        (rem_qty, user_id, sym),
                    )

                self.conn.execute(
                    "UPDATE orders SET remaining_qty = 0, status = 'CANCELLED', updated_at = ? WHERE id = ?",
                    (now, order_id),
                )
                book.remove_resting(order_id)
                book.remove_stop_order(order_id)
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                self._reload_symbol(sym)
                raise

            updated = self.conn.execute(
                """
                SELECT id, seq, user_id, symbol, side, order_type, price_cents, stop_price_cents,
                       quantity, disclosed_qty, filled_qty, remaining_qty, status, created_at, updated_at
                FROM orders WHERE id = ?
                """,
                (order_id,),
            ).fetchone()
            return self._row_to_order(updated).to_dict()

    def modify_order(
        self,
        user_id: int,
        order_id: int,
        new_price_cents: int | None = None,
        new_quantity: int | None = None,
    ) -> dict[str, Any]:
        if new_price_cents is None and new_quantity is None:
            raise ValidationError("Specify a new price or quantity to modify the order.")
        if new_price_cents is not None and new_price_cents <= 0:
            raise ValidationError("Price must be a positive amount.")
        if new_quantity is not None and new_quantity <= 0:
            raise ValidationError("Quantity must be a positive integer.")

        with self._lock:
            row = self.conn.execute(
                """
                SELECT id, seq, user_id, symbol, side, order_type, price_cents, stop_price_cents,
                       quantity, disclosed_qty, filled_qty, remaining_qty, status, created_at, updated_at
                FROM orders WHERE id = ?
                """,
                (order_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("Order not found.")
            if int(row["user_id"]) != user_id:
                raise ForbiddenError("You can only modify your own orders.")
            if row["status"] not in ("OPEN", "PARTIAL") or row["order_type"] != "LIMIT":
                raise ValidationError("Only open or partially filled limit orders can be modified.")

            sym = row["symbol"]
            book = self.books[sym]
            order = book.orders.get(order_id)
            if order is None:
                raise ValidationError("Order is no longer active on the book.")

            old_price = int(order.price_cents)  # type: ignore[arg-type]
            old_rem = order.remaining_qty
            target_price = new_price_cents if new_price_cents is not None else old_price
            target_total_qty = new_quantity if new_quantity is not None else order.quantity

            if target_total_qty <= order.filled_qty:
                raise ValidationError(
                    f"New total quantity ({target_total_qty}) must exceed filled quantity ({order.filled_qty}). Cancel instead."
                )
            target_rem = target_total_qty - order.filled_qty

            if target_price == old_price and target_rem == old_rem:
                return {"order": order.to_dict(), "trades": []}

            # Check reservation delta
            user_row = self.conn.execute(
                "SELECT cash_cents, reserved_cash_cents FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            pos_row = self.conn.execute(
                "SELECT shares, reserved_shares FROM positions WHERE user_id = ? AND symbol = ?",
                (user_id, sym),
            ).fetchone()

            avail_cash = int(user_row["cash_cents"]) - int(user_row["reserved_cash_cents"])
            avail_shares = int(pos_row["shares"]) - int(pos_row["reserved_shares"])

            if order.side == "BUY":
                cash_delta = (target_price * target_rem) - (old_price * old_rem)
                if cash_delta > avail_cash:
                    raise ValidationError(
                        f"Insufficient available cash for order modification (${avail_cash / 100:.2f} available)."
                    )
                shares_delta = 0
            else:
                shares_delta = target_rem - old_rem
                if shares_delta > avail_shares:
                    raise ValidationError(
                        f"Insufficient available {sym} shares for order modification ({avail_shares} available)."
                    )
                cash_delta = 0

            now = _now_iso()
            preserves_priority = (target_price == old_price) and (target_rem <= old_rem)

            try:
                if cash_delta != 0:
                    self.conn.execute(
                        "UPDATE users SET reserved_cash_cents = reserved_cash_cents + ? WHERE id = ?",
                        (cash_delta, user_id),
                    )
                if shares_delta != 0:
                    self.conn.execute(
                        "UPDATE positions SET reserved_shares = reserved_shares + ? WHERE user_id = ? AND symbol = ?",
                        (shares_delta, user_id, sym),
                    )

                if preserves_priority:
                    order.quantity = target_total_qty
                    order.remaining_qty = target_rem
                    order.updated_at = now
                    self.conn.execute(
                        "UPDATE orders SET quantity = ?, remaining_qty = ?, updated_at = ? WHERE id = ?",
                        (target_total_qty, target_rem, now, order_id),
                    )
                    self.conn.commit()
                    return {"order": order.to_dict(), "trades": []}

                # Price change or size increase loses time priority and re-enters matching
                book.remove_resting(order_id)
                new_seq = self._next_seq
                self._next_seq += 1

                order.seq = new_seq
                order.price_cents = target_price
                order.quantity = target_total_qty
                order.remaining_qty = target_rem
                order.updated_at = now

                self.conn.execute(
                    """
                    UPDATE orders
                    SET seq = ?, price_cents = ?, quantity = ?, remaining_qty = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_seq, target_price, target_total_qty, target_rem, now, order_id),
                )
                trades = self._match_with_stops(book, order, now)
                self.conn.commit()
                return {"order": order.to_dict(), "trades": trades}
            except Exception:
                self.conn.rollback()
                self._reload_symbol(sym)
                raise
