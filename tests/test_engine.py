from __future__ import annotations

from pathlib import Path

import pytest

from app.db import get_connection, init_db
from app.engine import ExchangeService, ForbiddenError, ValidationError


@pytest.fixture()
def exchange(tmp_path: Path) -> ExchangeService:
    conn = get_connection(tmp_path / "test_engine.db")
    init_db(conn)
    svc = ExchangeService(conn)
    yield svc
    conn.close()


def test_price_time_priority_and_price_improvement(exchange: ExchangeService) -> None:
    alice = exchange.register_user("alice", "StrongPass1!")
    bob = exchange.register_user("bob", "StrongPass2!")
    carol = exchange.register_user("carol", "StrongPass3!")

    # Alice and Bob both place sells at $100.00; Alice arrives first
    s1 = exchange.place_order(alice["id"], "AAPL", "SELL", "LIMIT", 10, 10_000)["order"]
    s2 = exchange.place_order(bob["id"], "AAPL", "SELL", "LIMIT", 10, 10_000)["order"]

    # Carol bids $105.00 for 15 shares -> must match Alice first (10), then Bob (5), both at $100.00
    res = exchange.place_order(carol["id"], "AAPL", "BUY", "LIMIT", 15, 10_500)
    assert len(res["trades"]) == 2
    assert res["trades"][0]["sell_order_id"] == s1["id"]
    assert res["trades"][0]["price_cents"] == 10_000
    assert res["trades"][0]["quantity"] == 10
    assert res["trades"][1]["sell_order_id"] == s2["id"]
    assert res["trades"][1]["price_cents"] == 10_000
    assert res["trades"][1]["quantity"] == 5

    # Carol paid $1,500.00 (not $1,575.00) and has 0 reserved cash left
    carol_after = exchange.get_user_portfolio(carol["id"])
    assert carol_after["cash_cents"] == 10_000_000 - 150_000
    assert carol_after["reserved_cash_cents"] == 0
    aapl_pos = next(p for p in carol_after["positions"] if p["symbol"] == "AAPL")
    assert aapl_pos["shares"] == 115

    # Bob should have 5 remaining shares reserved on the book
    book = exchange.get_order_book("AAPL")
    assert book["asks"] == [{"price_cents": 10_000, "price": 100.0, "quantity": 5, "order_count": 1}]


def test_market_order_sweep_and_insufficient_liquidity(exchange: ExchangeService) -> None:
    seller = exchange.register_user("seller", "StrongPass1!")
    buyer = exchange.register_user("buyer", "StrongPass2!")

    with pytest.raises(ValidationError):
        exchange.place_order(buyer["id"], "MSFT", "BUY", "MARKET", 5)

    exchange.place_order(seller["id"], "MSFT", "SELL", "LIMIT", 4, 20_000)
    exchange.place_order(seller["id"], "MSFT", "SELL", "LIMIT", 6, 21_000)

    res = exchange.place_order(buyer["id"], "MSFT", "BUY", "MARKET", 7)
    assert res["order"]["status"] == "FILLED"
    assert res["order"]["filled_qty"] == 7
    assert [t["price_cents"] for t in res["trades"]] == [20_000, 21_000]
    assert [t["quantity"] for t in res["trades"]] == [4, 3]


def test_cancel_releases_reservation_and_enforces_ownership(exchange: ExchangeService) -> None:
    alice = exchange.register_user("alice", "StrongPass1!")
    bob = exchange.register_user("bob", "StrongPass2!")

    order = exchange.place_order(alice["id"], "NVDA", "BUY", "LIMIT", 10, 12_000)["order"]
    assert exchange.get_user_portfolio(alice["id"])["reserved_cash_cents"] == 120_000

    with pytest.raises(ForbiddenError):
        exchange.cancel_order(bob["id"], order["id"])

    cancelled = exchange.cancel_order(alice["id"], order["id"])
    assert cancelled["status"] == "CANCELLED"
    assert cancelled["remaining_qty"] == 0
    assert exchange.get_user_portfolio(alice["id"])["reserved_cash_cents"] == 0
    assert exchange.get_order_book("NVDA")["bids"] == []


def test_modify_preserves_or_loses_priority_correctly(exchange: ExchangeService) -> None:
    u1 = exchange.register_user("trader1", "StrongPass1!")
    u2 = exchange.register_user("trader2", "StrongPass2!")
    u3 = exchange.register_user("trader3", "StrongPass3!")

    o1 = exchange.place_order(u1["id"], "TSLA", "BUY", "LIMIT", 10, 25_000)["order"]
    o2 = exchange.place_order(u2["id"], "TSLA", "BUY", "LIMIT", 10, 25_000)["order"]

    # Decreasing quantity at same price preserves o1 ahead of o2
    mod_down = exchange.modify_order(u1["id"], o1["id"], new_price_cents=25_000, new_quantity=6)["order"]
    assert mod_down["seq"] == o1["seq"]
    assert exchange.get_user_portfolio(u1["id"])["reserved_cash_cents"] == 150_000

    # Increasing quantity loses priority -> moves behind o2
    mod_up = exchange.modify_order(u1["id"], o1["id"], new_price_cents=25_000, new_quantity=12)["order"]
    assert mod_up["seq"] > o2["seq"]

    # Incoming sell of 10 shares must match o2 first, not o1
    sell_res = exchange.place_order(u3["id"], "TSLA", "SELL", "LIMIT", 10, 25_000)
    assert sell_res["trades"][0]["buy_order_id"] == o2["id"]


def test_startup_reload_restores_open_orders(tmp_path: Path) -> None:
    db_file = tmp_path / "persist.db"
    conn1 = get_connection(db_file)
    init_db(conn1)
    ex1 = ExchangeService(conn1)
    alice = ex1.register_user("alice", "StrongPass1!")
    ex1.place_order(alice["id"], "GOOGL", "SELL", "LIMIT", 5, 18_000)
    conn1.close()

    conn2 = get_connection(db_file)
    ex2 = ExchangeService(conn2)
    book = ex2.get_order_book("GOOGL")
    assert book["asks"] == [{"price_cents": 18_000, "price": 180.0, "quantity": 5, "order_count": 1}]
    conn2.close()
