# Udupi Gardenia POS (Target RBS)

Zero-dependency local restaurant and POS billing system built with Python 3 standard library (`http.server` + `sqlite3`) and a classic keyboard-driven web interface.

## Features

- **Fast Code-Entry Billing**: Keyboard-first POS screen (`F1`-`F9`, `+`, `ESC`), item search, table/waiter tracking, discounts, and 80mm thermal receipt + UPI QR printing.
- **KOT & Daily Closing**: Kitchen Order Ticket generation (`F8`) and end-of-day Z-Report (`F6`) with business-day rollover at 05:00 AM.
- **Role-Based Access Control**: `admin` and `cashier` roles enforced server-side across all read and write endpoints.
- **Decimal Financial Math & Concurrency Locking**: Monetary calculations use `Decimal` (`ROUND_HALF_UP`) with `BEGIN IMMEDIATE` write transactions and SQLite WAL mode to prevent duplicate bill/KOT numbers.
- **Automated Backups**: Consistent online SQLite backups (`sqlite3.Connection.backup`) created on startup, on daily close, and on demand via `F5 SETUP`.

## Quick Start

```bash
python server.py
```

Or on Windows, double-click `start.bat`.

On first run (when the database has no users), the server creates an `admin` account with a randomly generated one-time password printed to the console and requires a password change on first login.

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `UDUPI_PORT` | `8765` | HTTP listen port on `127.0.0.1` |
| `UDUPI_DB_PATH` | `./udupi_pos.db` | SQLite database file path |
| `UDUPI_BACKUP_DIR` | `./backups` | Directory for SQLite backups |
| `UDUPI_ADMIN_PASSWORD` | *(random)* | Optional initial admin password (>= 8 chars, non-default) |
| `UDUPI_FORCE_PASSWORD_CHANGE` | `0` | Set to `1` to require password change even with `UDUPI_ADMIN_PASSWORD` |
| `UDUPI_SESSION_IDLE_MINUTES` | `120` | Idle session timeout in minutes |
| `UDUPI_SESSION_MAX_HOURS` | `12` | Absolute session lifetime in hours |
| `UDUPI_NO_BROWSER` | `0` | Set to `1` to disable launching the browser automatically |

## Running Tests

```bash
python -m unittest discover -s tests -v
```
