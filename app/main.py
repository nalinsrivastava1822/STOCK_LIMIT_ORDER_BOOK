from __future__ import annotations

import csv
import io
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect, status
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.auth import create_reset_token, create_session_token, verify_reset_token, verify_session_token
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
    email: str | None = Field(default=None, max_length=120)


class ChangePasswordPayload(BaseModel):
    current_password: str = Field(min_length=8, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class ResetRequestPayload(BaseModel):
    username: str = Field(min_length=3, max_length=32)


class ResetConfirmPayload(BaseModel):
    token: str = Field(min_length=10)
    new_password: str = Field(min_length=8, max_length=128)


class PlaceOrderPayload(BaseModel):
    symbol: str = Field(min_length=1, max_length=10)
    side: str
    order_type: str
    quantity: int = Field(gt=0, le=1_000_000)
    price: str | float | int | None = None
    stop_price: str | float | int | None = None
    disclosed_qty: int | None = Field(default=None, gt=0, le=1_000_000)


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

    def require_admin_id(user_id: int = Depends(get_current_user_id)) -> int:
        user = exchange.get_user_portfolio(user_id)
        if not user.get("is_admin"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin privileges required.")
        return user_id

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
        user = exchange.register_user(payload.username, payload.password, email=payload.email)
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

    @app.post("/api/auth/change-password")
    async def change_password(
        payload: ChangePasswordPayload,
        user_id: int = Depends(get_current_user_id),
    ) -> dict[str, str]:
        exchange.change_password(user_id, payload.current_password, payload.new_password)
        return {"status": "password_updated"}

    @app.post("/api/auth/request-reset")
    async def request_password_reset(payload: ResetRequestPayload) -> dict[str, Any]:
        user = exchange.find_user_by_username(payload.username)
        if user is None:
            raise NotFoundError("Account not found for that username.")
        token = create_reset_token(int(user["id"]), user["username"])
        return {"status": "reset_token_issued", "reset_token": token, "expires_in_seconds": 900}

    @app.post("/api/auth/reset-password")
    async def confirm_password_reset(payload: ResetConfirmPayload) -> dict[str, str]:
        data = verify_reset_token(payload.token)
        if data is None or "uid" not in data:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired reset token.")
        exchange.reset_password_for_user(int(data["uid"]), payload.new_password)
        return {"status": "password_reset"}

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
        stop_price_cents = _dollars_to_cents(payload.stop_price)
        result = exchange.place_order(
            user_id=user_id,
            symbol=payload.symbol,
            side=payload.side,
            order_type=payload.order_type,
            quantity=payload.quantity,
            price_cents=price_cents,
            stop_price_cents=stop_price_cents,
            disclosed_qty=payload.disclosed_qty,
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

    @app.get("/api/export/my-orders.csv")
    async def export_my_orders_csv(user_id: int = Depends(get_current_user_id)) -> StreamingResponse:
        orders = exchange.get_user_orders(user_id, limit=500)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["order_id", "symbol", "side", "type", "price", "stop_price", "quantity", "disclosed_qty", "filled_qty", "status", "created_at"])
        for o in orders:
            writer.writerow([
                o["id"], o["symbol"], o["side"], o["order_type"],
                f"{o['price']:.2f}" if o["price"] is not None else "",
                f"{o['stop_price']:.2f}" if o.get("stop_price") is not None else "",
                o["quantity"], o.get("disclosed_qty") or "", o["filled_qty"], o["status"], o["created_at"],
            ])
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="my_orders.csv"'},
        )

    # Admin-only endpoints
    @app.get("/api/admin/users")
    async def admin_list_users(_admin_id: int = Depends(require_admin_id)) -> dict[str, Any]:
        return {"users": exchange.list_all_users()}

    @app.get("/api/admin/orders")
    async def admin_list_orders(
        symbol: str | None = None,
        _admin_id: int = Depends(require_admin_id),
    ) -> dict[str, Any]:
        return {"orders": exchange.list_all_orders(symbol=symbol)}

    @app.get("/api/admin/export/orders.csv")
    async def admin_export_orders_csv(_admin_id: int = Depends(require_admin_id)) -> StreamingResponse:
        orders = exchange.list_all_orders(limit=1000)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["order_id", "username", "symbol", "side", "type", "price", "stop_price", "quantity", "disclosed_qty", "filled_qty", "status", "created_at"])
        for o in orders:
            writer.writerow([
                o["id"], o["username"], o["symbol"], o["side"], o["order_type"],
                f"{o['price']:.2f}" if o["price"] is not None else "",
                f"{o['stop_price']:.2f}" if o.get("stop_price") is not None else "",
                o["quantity"], o.get("disclosed_qty") or "", o["filled_qty"], o["status"], o["created_at"],
            ])
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="all_exchange_orders.csv"'},
        )

    @app.post("/api/admin/users/bulk-create")
    async def admin_bulk_create_users(
        file: UploadFile = File(...),
        _admin_id: int = Depends(require_admin_id),
    ) -> dict[str, Any]:
        raw = await file.read()
        text = raw.decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames or "username" not in [f.strip().lower() for f in reader.fieldnames]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="CSV must include header columns: username, password (optional: email, cash, is_admin).",
            )
        normalized_rows = [{k.strip().lower(): v for k, v in row.items() if k} for row in reader]
        return exchange.bulk_create_users(normalized_rows)

    @app.post("/api/admin/users/bulk-delete")
    async def admin_bulk_delete_users(
        file: UploadFile = File(...),
        admin_id: int = Depends(require_admin_id),
    ) -> dict[str, Any]:
        raw = await file.read()
        text = raw.decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames or "username" not in [f.strip().lower() for f in reader.fieldnames]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="CSV must include a 'username' header column.",
            )
        usernames = []
        for row in reader:
            norm = {k.strip().lower(): v for k, v in row.items() if k}
            if norm.get("username"):
                usernames.append(norm["username"])
        result = exchange.bulk_delete_users(usernames, acting_admin_id=admin_id)
        for sym in SUPPORTED_SYMBOLS:
            await broadcast_market_update(sym)
        return result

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
