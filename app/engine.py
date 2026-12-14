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
            "quantity": self.quantity,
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
                "quantity": sum(o.remaining_qty for o in self.bids[p]),
                "order_count": len(self.bids[p]),
            }
            for p in bid_prices
        ]
        asks_out = [
            {
                "price_cents": p,
                "price": round(p / 100, 2),
                "quantity": sum(o.remaining_qty for o in self.asks[p]),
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

    def _load_open_orders(self) -> None:
        with self._lock:
            row = self.conn.execute("SELECT COALESCE(MAX(seq), 0) AS max_seq FROM orders").fetchone()
            self._next_seq = int(row["max_seq"]) + 1

            for sym in SUPPORTED_SYMBOLS:
                self.books[sym] = SymbolOrderBook(sym)

            rows = self.conn.execute(
                """
                SELECT id, seq, user_id, symbol, side, order_type, price_cents,
                       quantity, filled_qty, remaining_qty, status, created_at, updated_at
                FROM orders
                WHERE status IN ('OPEN', 'PARTIAL') AND remaining_qty > 0
                ORDER BY seq ASC
                """
            ).fetchall()
            for r in rows:
                if r["symbol"] in self.books:
                    entry = OrderEntry(
                        id=r["id"],
                        seq=r["seq"],
                        user_id=r["user_id"],
                        symbol=r["symbol"],
                        side=r["side"],
                        order_type=r["order_type"],
                        price_cents=r["price_cents"],
                        quantity=r["quantity"],
                        filled_qty=r["filled_qty"],
                        remaining_qty=r["remaining_qty"],
                        status=r["status"],
                        created_at=r["created_at"],
                        updated_at=r["updated_at"],
                    )
                    self.books[r["symbol"]].add_resting(entry)

    def _reload_symbol(self, symbol: str) -> None:
        book = SymbolOrderBook(symbol)
        rows = self.conn.execute(
            """
            SELECT id, seq, user_id, symbol, side, order_type, price_cents,
                   quantity, filled_qty, remaining_qty, status, created_at, updated_at
            FROM orders
            WHERE symbol = ? AND status IN ('OPEN', 'PARTIAL') AND remaining_qty > 0
            ORDER BY seq ASC
            """,
            (symbol,),
        ).fetchall()
        for r in rows:
            book.add_resting(
                OrderEntry(
                    id=r["id"],
                    seq=r["seq"],
                    user_id=r["user_id"],
                    symbol=r["symbol"],
                    side=r["side"],
                    order_type=r["order_type"],
                    price_cents=r["price_cents"],
                    quantity=r["quantity"],
                    filled_qty=r["filled_qty"],
                    remaining_qty=r["remaining_qty"],
                    status=r["status"],
                    created_at=r["created_at"],
                    updated_at=r["updated_at"],
                )
            )
        self.books[symbol] = book

    def _validate_symbol(self, symbol: str) -> str:
        sym = symbol.strip().upper()
        if sym not in self.books:
            raise ValidationError(f"Unsupported symbol '{symbol}'. Supported: {', '.join(SUPPORTED_SYMBOLS)}.")
        return sym

    def register_user(self, username: str, password: str) -> dict[str, Any]:
        clean_user = username.strip()
        if len(clean_user) < 3 or len(clean_user) > 32 or not clean_user.replace("_", "").replace("-", "").isalnum():
            raise ValidationError("Username must be 3-32 characters (letters, numbers, '_' or '-').")
        if len(password) < 8:
            raise ValidationError("Password must be at least 8 characters long.")

        pw_hash = hash_password(password)
        now = _now_iso()

        with self._lock:
            existing = self.conn.execute(
                "SELECT id FROM users WHERE username = ?", (clean_user,)
            ).fetchone()
            if existing is not None:
                raise ValidationError("Username is already registered.")

            try:
                cur = self.conn.execute(
                    """
                    INSERT INTO users (username, password_hash, cash_cents, reserved_cash_cents, created_at)
                    VALUES (?, ?, ?, 0, ?)
                    """,
                    (clean_user, pw_hash, INITIAL_CASH_CENTS, now),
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

    def get_user_portfolio(self, user_id: int) -> dict[str, Any]:
        with self._lock:
            user = self.conn.execute(
                "SELECT id, username, cash_cents, reserved_cash_cents, created_at FROM users WHERE id = ?",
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
                    SELECT id, seq, user_id, symbol, side, order_type, price_cents,
                           quantity, filled_qty, remaining_qty, status, created_at, updated_at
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
                    SELECT id, seq, user_id, symbol, side, order_type, price_cents,
                           quantity, filled_qty, remaining_qty, status, created_at, updated_at
                    FROM orders
                    WHERE user_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (user_id, limit),
                ).fetchall()

        return [
            OrderEntry(
                id=r["id"],
                seq=r["seq"],
                user_id=r["user_id"],
                symbol=r["symbol"],
                side=r["side"],
                order_type=r["order_type"],
                price_cents=r["price_cents"],
                quantity=r["quantity"],
                filled_qty=r["filled_qty"],
                remaining_qty=r["remaining_qty"],
                status=r["status"],
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            ).to_dict()
            for r in rows
        ]

    def place_order(
        self,
        user_id: int,
        symbol: str,
        side: str,
        order_type: str,
        quantity: int,
        price_cents: int | None = None,
    ) -> dict[str, Any]:
        sym = self._validate_symbol(symbol)
        clean_side = side.strip().upper()
        clean_type = order_type.strip().upper()

        if clean_side not in ("BUY", "SELL"):
            raise ValidationError("Side must be BUY or SELL.")
        if clean_type not in ("LIMIT", "MARKET"):
            raise ValidationError("Order type must be LIMIT or MARKET.")
        if quantity <= 0:
            raise ValidationError("Quantity must be a positive integer.")
        if clean_type == "LIMIT":
            if price_cents is None or price_cents <= 0:
                raise ValidationError("Limit orders require a positive price.")
        else:
            price_cents = None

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

            if clean_type == "LIMIT":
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
                # Reserve funds/shares for LIMIT orders up front
                if clean_type == "LIMIT":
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

                cur = self.conn.execute(
                    """
                    INSERT INTO orders (
                        seq, user_id, symbol, side, order_type, price_cents,
                        quantity, filled_qty, remaining_qty, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 'OPEN', ?, ?)
                    """,
                    (seq, user_id, sym, clean_side, clean_type, price_cents, quantity, quantity, now, now),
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
                    quantity=quantity,
                    filled_qty=0,
                    remaining_qty=quantity,
                    status="OPEN",
                    created_at=now,
                    updated_at=now,
                )

                trades = self._match_order(book, order, now)
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                self._reload_symbol(sym)
                raise

            return {"order": order.to_dict(), "trades": trades}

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
                SELECT id, seq, user_id, symbol, side, order_type, price_cents,
                       quantity, filled_qty, remaining_qty, status, created_at, updated_at
                FROM orders WHERE id = ?
                """,
                (order_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("Order not found.")
            if int(row["user_id"]) != user_id:
                raise ForbiddenError("You can only cancel your own orders.")
            if row["status"] not in ("OPEN", "PARTIAL"):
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
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                self._reload_symbol(sym)
                raise

            updated = self.conn.execute(
                """
                SELECT id, seq, user_id, symbol, side, order_type, price_cents,
                       quantity, filled_qty, remaining_qty, status, created_at, updated_at
                FROM orders WHERE id = ?
                """,
                (order_id,),
            ).fetchone()
            return OrderEntry(
                id=updated["id"],
                seq=updated["seq"],
                user_id=updated["user_id"],
                symbol=updated["symbol"],
                side=updated["side"],
                order_type=updated["order_type"],
                price_cents=updated["price_cents"],
                quantity=updated["quantity"],
                filled_qty=updated["filled_qty"],
                remaining_qty=updated["remaining_qty"],
                status=updated["status"],
                created_at=updated["created_at"],
                updated_at=updated["updated_at"],
            ).to_dict()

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
                SELECT id, seq, user_id, symbol, side, order_type, price_cents,
                       quantity, filled_qty, remaining_qty, status, created_at, updated_at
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
                trades = self._match_order(book, order, now)
                self.conn.commit()
                return {"order": order.to_dict(), "trades": trades}
            except Exception:
                self.conn.rollback()
                self._reload_symbol(sym)
                raise
