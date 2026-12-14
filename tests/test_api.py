from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app


def test_full_trading_lifecycle_and_websocket(tmp_path: Path) -> None:
    app = create_app(tmp_path / "api_test.db")
    with TestClient(app) as client:
        # Index & security headers
        home = client.get("/")
        assert home.status_code == 200
        assert home.headers["x-content-type-options"] == "nosniff"
        assert home.headers["x-frame-options"] == "DENY"

        # Register two distinct users via separate clients
        with TestClient(app) as seller_client, TestClient(app) as buyer_client:
            r1 = seller_client.post("/api/auth/register", json={"username": "seller1", "password": "Password123!"})
            assert r1.status_code == 201

            r2 = buyer_client.post("/api/auth/register", json={"username": "buyer1", "password": "Password123!"})
            assert r2.status_code == 201

            with client.websocket_connect("/ws/AAPL") as ws:
                initial = ws.receive_json()
                assert initial["type"] == "book_update"
                assert initial["symbol"] == "AAPL"

                # Seller places limit sell 5 @ $150.25
                s_res = seller_client.post(
                    "/api/orders",
                    json={"symbol": "AAPL", "side": "SELL", "order_type": "LIMIT", "quantity": 5, "price": "150.25"},
                )
                assert s_res.status_code == 201
                ws_msg1 = ws.receive_json()
                assert ws_msg1["order_book"]["best_ask"] == 150.25

                # Buyer matches 3 @ $150.25
                b_res = buyer_client.post(
                    "/api/orders",
                    json={"symbol": "AAPL", "side": "BUY", "order_type": "LIMIT", "quantity": 3, "price": "151.00"},
                )
                assert b_res.status_code == 201
                assert len(b_res.json()["trades"]) == 1
                assert b_res.json()["trades"][0]["price"] == 150.25

                ws_msg2 = ws.receive_json()
                assert ws_msg2["order_book"]["asks"][0]["quantity"] == 2
                assert len(ws_msg2["recent_trades"]) == 1

                # Modify remaining sell order
                sell_id = s_res.json()["order"]["id"]
                mod_res = seller_client.patch(f"/api/orders/{sell_id}", json={"price": "152.00", "quantity": 6})
                assert mod_res.status_code == 200
                assert mod_res.json()["order"]["remaining_qty"] == 3

                # CSV exports
                csv_book = client.get("/api/export/orderbook/AAPL.csv")
                assert csv_book.status_code == 200
                assert "152.00" in csv_book.text

                csv_trades = client.get("/api/export/trades/AAPL.csv")
                assert csv_trades.status_code == 200
                assert "150.25" in csv_trades.text

                # Logout clears cookies & sets Clear-Site-Data
                out_res = seller_client.post("/api/auth/logout")
                assert out_res.status_code == 200
                assert "cookies" in out_res.headers.get("clear-site-data", "")
                assert seller_client.get("/api/me").status_code == 401
