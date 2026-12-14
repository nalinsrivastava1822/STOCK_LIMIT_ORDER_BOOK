from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.db import get_connection, init_db
from app.engine import ExchangeService
from app.main import create_app


def test_iceberg_disclosed_quantity_and_stop_limit_trigger(tmp_path: Path) -> None:
    conn = get_connection(tmp_path / "adv_engine.db")
    init_db(conn)
    ex = ExchangeService(conn)

    seller = ex.register_user("seller", "StrongPass1!")
    buyer = ex.register_user("buyer", "StrongPass2!")
    stopper = ex.register_user("stopper", "StrongPass3!")

    # Iceberg sell: 100 total, 20 disclosed on L2 book
    ice = ex.place_order(
        seller["id"], "AAPL", "SELL", "LIMIT", 100, price_cents=10_000, disclosed_qty=20
    )["order"]
    assert ice["visible_qty"] == 20
    snap = ex.get_order_book("AAPL")
    assert snap["asks"][0]["quantity"] == 20

    # Stop-limit sell triggers if a trade prints <= $95.00
    stop_ord = ex.place_order(
        stopper["id"],
        "AAPL",
        "SELL",
        "STOP_LIMIT",
        10,
        price_cents=9_400,
        stop_price_cents=9_500,
    )["order"]
    assert stop_ord["status"] == "STOP_PENDING"

    # Resting bid at $95.00 + matching sell at $95.00 prints $95.00 and triggers stop_ord!
    ex.place_order(buyer["id"], "AAPL", "BUY", "LIMIT", 15, price_cents=9_500)
    res = ex.place_order(seller["id"], "AAPL", "SELL", "LIMIT", 5, price_cents=9_500)
    # 5 filled directly + 10 filled by triggered stop-limit order against buyer's remaining 10 @ $95.00
    assert len(res["trades"]) == 2
    assert sum(t["quantity"] for t in res["trades"]) == 15
    conn.close()


def test_password_reset_and_admin_bulk_csv_endpoints(tmp_path: Path) -> None:
    app = create_app(tmp_path / "adv_api.db")
    with TestClient(app) as admin_client, TestClient(app) as trader_client:
        # First user becomes admin automatically; second user is non-admin
        r_admin = admin_client.post(
            "/api/auth/register",
            json={"username": "admin_user", "password": "Password123!", "email": "admin@example.com"},
        )
        assert r_admin.status_code == 201
        assert r_admin.json()["user"]["is_admin"] is True

        r_trader = trader_client.post(
            "/api/auth/register",
            json={"username": "trader_one", "password": "Password123!"},
        )
        assert r_trader.status_code == 201
        assert r_trader.json()["user"]["is_admin"] is False

        # Non-admin blocked from admin endpoints
        assert trader_client.get("/api/admin/users").status_code == 403

        # Password reset token flow
        tok_res = trader_client.post("/api/auth/request-reset", json={"username": "trader_one"})
        assert tok_res.status_code == 200
        reset_tok = tok_res.json()["reset_token"]
        conf_res = trader_client.post(
            "/api/auth/reset-password",
            json={"token": reset_tok, "new_password": "NewPassword99!"},
        )
        assert conf_res.status_code == 200
        assert (
            trader_client.post(
                "/api/auth/login", json={"username": "trader_one", "password": "Password123!"}
            ).status_code
            == 401
        )
        assert (
            trader_client.post(
                "/api/auth/login", json={"username": "trader_one", "password": "NewPassword99!"}
            ).status_code
            == 200
        )

        # Bulk create users via CSV
        create_csv = b"username,password,email,cash\nbulk_a,BulkPass1!,a@example.com,50000\nbulk_b,BulkPass2!,b@example.com,25000\n"
        bc_res = admin_client.post(
            "/api/admin/users/bulk-create",
            files={"file": ("users.csv", create_csv, "text/csv")},
        )
        assert bc_res.status_code == 200
        assert bc_res.json()["created"] == ["bulk_a", "bulk_b"]

        # Place an order as bulk_a, verify admin views & CSV export, then bulk delete
        with TestClient(app) as bulk_client:
            assert (
                bulk_client.post("/api/auth/login", json={"username": "bulk_a", "password": "BulkPass1!"}).status_code
                == 200
            )
            assert (
                bulk_client.post(
                    "/api/orders",
                    json={"symbol": "NVDA", "side": "BUY", "order_type": "LIMIT", "quantity": 5, "price": "120.00"},
                ).status_code
                == 201
            )
            assert bulk_client.get("/api/export/my-orders.csv").status_code == 200

        assert len(admin_client.get("/api/admin/orders").json()["orders"]) == 1
        assert admin_client.get("/api/admin/export/orders.csv").status_code == 200

        delete_csv = b"username\nbulk_a\nbulk_b\nadmin_user\n"
        bd_res = admin_client.post(
            "/api/admin/users/bulk-delete",
            files={"file": ("delete.csv", delete_csv, "text/csv")},
        )
        assert bd_res.status_code == 200
        assert bd_res.json()["deleted"] == ["bulk_a", "bulk_b"]
        # Admin cannot delete self & NVDA book cleared cleanly when bulk_a was deleted
        assert len(bd_res.json()["skipped"]) == 1
        assert admin_client.get("/api/orderbook/NVDA").json()["bids"] == []
