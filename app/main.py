from __future__ import annotations

import csv
import io
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect, status
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.auth import create_session_token, verify_session_token
from app.config import SESSION_COOKIE_NAME, SESSION_TTL_SECONDS, SUPPORTED_SYMBOLS, get_db_path
from app.db import get_connection, init_db
from app.engine import (
    AuthenticationError,
    ExchangeError,
    ExchangeService,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from app.ws import ConnectionManager

STATIC_DIR = Path(__file__).resolve().parent / "static"


class AuthPayload(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=8, max_length=128)


class PlaceOrderPayload(BaseModel):
    symbol: str = Field(min_length=1, max_length=10)
    side: str
    order_type: str
    quantity: int = Field(gt=0, le=1_000_000)
    price: str | float | int | None = None


class ModifyOrderPayload(BaseModel):
    price: str | float | int | None = None
    quantity: int | None = Field(default=None, gt=0, le=1_000_000)


def _dollars_to_cents(raw_price: str | float | int | None) -> int | None:
    if raw_price is None or raw_price == "":
        return None
    try:
        dec = Decimal(str(raw_price).strip())
    except InvalidOperation as exc:
        raise ValidationError("Invalid price format.") from exc
    if dec <= 0:
        raise ValidationError("Price must be greater than 0.")
    scaled = dec * 100
    if scaled != scaled.to_integral_value():
        raise ValidationError("Price can have at most 2 decimal places (cents).")
    return int(scaled)


def _set_session_cookie(response: Response, request: Request, user_id: int, username: str) -> None:
    token = create_session_token(user_id, username)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=(request.url.scheme == "https"),
        max_age=SESSION_TTL_SECONDS,
        path="/",
    )


def create_app(db_path: Path | None = None) -> FastAPI:
    resolved_db_path = db_path or get_db_path()
    conn = get_connection(resolved_db_path)
    init_db(conn)
    exchange = ExchangeService(conn)
    ws_manager = ConnectionManager()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            conn.close()

    app = FastAPI(
        title="Stock Limit Order Book & Matching Engine",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.exchange = exchange
    app.state.ws_manager = ws_manager

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), geolocation=(), microphone=()"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self'; "
            "img-src 'self' data:; "
            "object-src 'none'; "
            "base-uri 'none'; "
            "frame-ancestors 'none'; "
            "form-action 'self'; "
            "connect-src 'self' ws: wss:"
        )
        return response

    @app.exception_handler(ExchangeError)
    async def handle_exchange_error(_request: Request, exc: ExchangeError) -> JSONResponse:
        if isinstance(exc, AuthenticationError):
            code = status.HTTP_401_UNAUTHORIZED
        elif isinstance(exc, ForbiddenError):
            code = status.HTTP_403_FORBIDDEN
        elif isinstance(exc, NotFoundError):
            code = status.HTTP_404_NOT_FOUND
        else:
            code = status.HTTP_400_BAD_REQUEST
        return JSONResponse(status_code=code, content={"detail": str(exc)})

    def get_current_user_id(request: Request) -> int:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        if not token:
            auth_header = request.headers.get("authorization", "")
            if auth_header.lower().startswith("bearer "):
                token = auth_header[7:].strip()
        payload = verify_session_token(token or "")
        if payload is None or "uid" not in payload:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
        return int(payload["uid"])

    async def broadcast_market_update(symbol: str, new_trades: list[dict[str, Any]] | None = None) -> None:
        payload = {
            "type": "book_update",
            "symbol": symbol,
            "order_book": exchange.get_order_book(symbol),
            "recent_trades": exchange.get_recent_trades(symbol, limit=30),
            "new_trades": new_trades or [],
        }
        await ws_manager.broadcast(symbol, payload)

    @app.get("/", include_in_schema=False)
    async def serve_index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/symbols")
    async def list_symbols() -> dict[str, list[str]]:
        return {"symbols": list(SUPPORTED_SYMBOLS)}

    @app.post("/api/auth/register", status_code=status.HTTP_201_CREATED)
    async def register(payload: AuthPayload, request: Request, response: Response) -> dict[str, Any]:
        user = exchange.register_user(payload.username, payload.password)
        _set_session_cookie(response, request, user["id"], user["username"])
        return {"user": user}

    @app.post("/api/auth/login")
    async def login(payload: AuthPayload, request: Request, response: Response) -> dict[str, Any]:
        user = exchange.authenticate_user(payload.username, payload.password)
        _set_session_cookie(response, request, user["id"], user["username"])
        return {"user": user}

    @app.post("/api/auth/logout")
    async def logout(response: Response) -> dict[str, str]:
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        response.headers["Clear-Site-Data"] = '"cookies", "storage", "cache"'
        return {"status": "logged_out"}

    @app.get("/api/me")
    async def get_me(user_id: int = Depends(get_current_user_id)) -> dict[str, Any]:
        return {"user": exchange.get_user_portfolio(user_id)}

    @app.get("/api/orderbook/{symbol}")
    async def get_orderbook(symbol: str, depth: int = 15) -> dict[str, Any]:
        clamped_depth = max(1, min(depth, 50))
        return exchange.get_order_book(symbol, depth=clamped_depth)

    @app.get("/api/trades/{symbol}")
    async def get_trades(symbol: str, limit: int = 30) -> dict[str, Any]:
        clamped_limit = max(1, min(limit, 200))
        return {"symbol": symbol.upper(), "trades": exchange.get_recent_trades(symbol, limit=clamped_limit)}

    @app.get("/api/orders")
    async def get_my_orders(
        symbol: str | None = None,
        user_id: int = Depends(get_current_user_id),
    ) -> dict[str, Any]:
        return {"orders": exchange.get_user_orders(user_id, symbol=symbol)}

    @app.post("/api/orders", status_code=status.HTTP_201_CREATED)
    async def submit_order(
        payload: PlaceOrderPayload,
        user_id: int = Depends(get_current_user_id),
    ) -> dict[str, Any]:
        price_cents = _dollars_to_cents(payload.price)
        result = exchange.place_order(
            user_id=user_id,
            symbol=payload.symbol,
            side=payload.side,
            order_type=payload.order_type,
            quantity=payload.quantity,
            price_cents=price_cents,
        )
        sym = result["order"]["symbol"]
        await broadcast_market_update(sym, result["trades"])
        return {
            "order": result["order"],
            "trades": result["trades"],
            "user": exchange.get_user_portfolio(user_id),
        }

    @app.patch("/api/orders/{order_id}")
    async def update_order(
        order_id: int,
        payload: ModifyOrderPayload,
        user_id: int = Depends(get_current_user_id),
    ) -> dict[str, Any]:
        price_cents = _dollars_to_cents(payload.price) if payload.price is not None else None
        result = exchange.modify_order(
            user_id=user_id,
            order_id=order_id,
            new_price_cents=price_cents,
            new_quantity=payload.quantity,
        )
        sym = result["order"]["symbol"]
        await broadcast_market_update(sym, result["trades"])
        return {
            "order": result["order"],
            "trades": result["trades"],
            "user": exchange.get_user_portfolio(user_id),
        }

    @app.delete("/api/orders/{order_id}")
    async def delete_order(
        order_id: int,
        user_id: int = Depends(get_current_user_id),
    ) -> dict[str, Any]:
        order = exchange.cancel_order(user_id=user_id, order_id=order_id)
        await broadcast_market_update(order["symbol"])
        return {"order": order, "user": exchange.get_user_portfolio(user_id)}

    @app.get("/api/export/orderbook/{symbol}.csv")
    async def export_orderbook_csv(symbol: str) -> StreamingResponse:
        snap = exchange.get_order_book(symbol, depth=50)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["symbol", "side", "price", "quantity", "order_count"])
        for level in snap["asks"]:
            writer.writerow([snap["symbol"], "ASK", f"{level['price']:.2f}", level["quantity"], level["order_count"]])
        for level in snap["bids"]:
            writer.writerow([snap["symbol"], "BID", f"{level['price']:.2f}", level["quantity"], level["order_count"]])
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{snap["symbol"]}_orderbook.csv"'},
        )

    @app.get("/api/export/trades/{symbol}.csv")
    async def export_trades_csv(symbol: str) -> StreamingResponse:
        sym = exchange._validate_symbol(symbol)
        trades = exchange.get_recent_trades(sym, limit=200)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["trade_id", "symbol", "price", "quantity", "buy_order_id", "sell_order_id", "executed_at"])
        for t in trades:
            writer.writerow([t["id"], t["symbol"], f"{t['price']:.2f}", t["quantity"], t["buy_order_id"], t["sell_order_id"], t["executed_at"]])
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{sym}_trades.csv"'},
        )

    @app.websocket("/ws/{symbol}")
    async def market_ws(websocket: WebSocket, symbol: str) -> None:
        # Validate same-origin on browser WebSocket handshakes to prevent CSWSH
        origin = websocket.headers.get("origin")
        host = websocket.headers.get("host")
        if origin and host and urlparse(origin).netloc != host:
            await websocket.close(code=1008)
            return

        try:
            sym = exchange._validate_symbol(symbol)
        except ValidationError:
            await websocket.close(code=1008)
            return

        await ws_manager.connect(sym, websocket)
        try:
            await websocket.send_json(
                {
                    "type": "book_update",
                    "symbol": sym,
                    "order_book": exchange.get_order_book(sym),
                    "recent_trades": exchange.get_recent_trades(sym, limit=30),
                    "new_trades": [],
                }
            )
            while True:
                # Keep connection open and handle optional client pings
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            await ws_manager.disconnect(sym, websocket)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    return app


app = create_app()
