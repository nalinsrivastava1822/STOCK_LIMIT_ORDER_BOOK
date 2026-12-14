# EquiBook — Stock Limit Order Book & Matching Engine

**Author:** Nalin

EquiBook is an original full-stack stock exchange simulator built with **Python**, **FastAPI**, **WebSockets**, and **SQLite**, featuring an in-process **price-time priority (FIFO) limit order book matching engine**, **Stop-Limit & Iceberg (disclosed quantity) orders**, **admin bulk CSV management**, and a real-time dark/light trading interface.

## Features

- **Price-Time Priority Matching Engine ([engine.py](app/engine.py))**
  - Supports **Limit**, **Market**, and **Stop-Limit** (`BUY` / `SELL`) orders, partial fills, and multi-level sweeps.
  - Supports **Iceberg / Disclosed Quantity** (`disclosed_qty`) so large limit orders reveal only a chosen visible quantity on the public L2 book.
  - Integer-cent internal accounting (`price_cents`) eliminates floating-point rounding errors.
  - Atomic cash & share reservations prevent overspending or overselling across open/stop orders and refund price improvement automatically on fills.
  - **Order Cancel & Modify:** Cancelling releases reserved funds/shares immediately; reducing size at the same price preserves FIFO queue priority, while changing price or increasing quantity re-queues and re-matches.
- **SQLite Persistence & Recovery ([db.py](app/db.py))**
  - Users, positions, orders (`OPEN`, `PARTIAL`, `STOP_PENDING`, `FILLED`, `CANCELLED`), and executed trades persist in SQLite (`WAL` mode) and reload in sequence order on startup.
- **Real-Time WebSocket Feed & Visual Depth ([ws.py](app/ws.py), [static/](app/static/))**
  - Per-symbol WebSocket streams (`/ws/{symbol}`) push updated L2 order book depth bars, trade price sparkline, and trade tape on every order event.
- **User Auth, Password Reset & Admin Operations ([auth.py](app/auth.py), [main.py](app/main.py))**
  - PBKDF2-HMAC-SHA256 password hashing, HMAC-SHA256 `HttpOnly` session cookies, authenticated password change, and self-service password reset tokens.
  - **Admin Panel:** Bulk create and bulk delete users via CSV upload, inspect all exchange users and orders, and export order book, trade tape, personal orders, and exchange-wide order logs as CSV.

## Project Structure

```text
stock-limit-order-book/
├── app/
│   ├── __init__.py
│   ├── auth.py        # PBKDF2 hashing, HMAC session & password-reset tokens
│   ├── config.py      # Supported symbols, initial balances, DB path config
│   ├── db.py          # SQLite schema & migration setup
│   ├── engine.py      # Price-time priority LOB, Stop-Limit, Iceberg & Admin logic
│   ├── main.py        # FastAPI REST, Admin CSV, Export & WebSocket endpoints
│   ├── ws.py          # Per-symbol WebSocket connection manager
│   └── static/
│       ├── index.html
│       ├── styles.css
│       └── app.js
├── tests/
│   ├── test_advanced.py
│   ├── test_api.py
│   └── test_engine.py
├── LICENSE
├── README.md
└── requirements.txt
```

## Quick Start

1. **Create and activate a virtual environment:**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```
2. **Install dependencies:**
   ```powershell
   pip install -r requirements.txt
   ```
3. **Run the server:**
   ```powershell
   uvicorn app.main:app --reload
   ```
4. **Open in your browser:**
   Navigate to `http://127.0.0.1:8000/`. (The first registered account automatically receives Admin access for testing the Admin CSV panel.)

## Running Tests

```powershell
pytest -v
```

## License

This project is licensed under the MIT License — see [LICENSE](LICENSE) for details.
