# EquiBook — Stock Limit Order Book & Matching Engine

**Author:** Nalin

EquiBook is an original full-stack stock exchange simulator built with **Python**, **FastAPI**, **WebSockets**, and **SQLite**, featuring an in-process **price-time priority (FIFO) limit order book matching engine** and a real-time dark/light trading interface.

## Features

- **Price-Time Priority Matching Engine**
  - Supports **Limit** and **Market** orders (`BUY` / `SELL`), partial fills, and multi-level book sweeps.
  - Integer-cent internal accounting (`price_cents`) eliminates floating-point rounding errors.
  - Atomic cash & share reservations prevent overspending or overselling across open orders, and refund price improvement automatically on fills.
  - **Order Cancel & Modify**: Cancelling releases reserved funds/shares immediately; reducing size at the same price preserves FIFO queue priority, while changing price or increasing quantity re-queues and re-matches.
- **SQLite Persistence & Recovery**
  - Users, positions, orders, and executed trades persist in SQLite (`WAL` mode).
  - Open and partially filled orders reload in sequence order on server startup to restore the live book.
- **Real-Time WebSocket Feed**
  - Per-symbol WebSocket streams (`/ws/{symbol}`) push updated L2 order book depth and recent trades immediately on every order event.
- **Authentication & Portfolio Management**
  - PBKDF2-HMAC-SHA256 password hashing and HMAC-SHA256 signed `HttpOnly` session cookies.
  - New accounts start with `$100,000.00` cash and `100` shares per ticker (`AAPL`, `MSFT`, `GOOGL`, `NVDA`, `TSLA`).
- **CSV Export**
  - Download live L2 order book snapshots and trade history per ticker as CSV.

## Project Structure

```text
stock-limit-order-book/
├── app/
│   ├── __init__.py
│   ├── auth.py        # PBKDF2 password hashing & HMAC session tokens
│   ├── config.py      # Supported symbols, initial balances, DB path config
│   ├── db.py          # SQLite schema & connection setup
│   ├── engine.py      # Price-time priority Limit Order Book & matching engine
│   ├── main.py        # FastAPI routes, security headers, WebSocket endpoint
│   ├── ws.py          # Per-symbol WebSocket connection manager
│   └── static/
│       ├── index.html
│       ├── styles.css
│       └── app.js
├── tests/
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
   Navigate to `http://127.0.0.1:8000/`.

## Running Tests

```powershell
pytest -v
```

## License

This project is licensed under the MIT License — see [LICENSE](LICENSE) for details.
