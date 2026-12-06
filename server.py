"""
Udupi Gardenia - Modern Restaurant & POS Billing System
Redesigned from TARGET Business Software Series (Target RBS).
Zero external dependencies: uses Python 3 standard library (http.server + sqlite3).
Compatible with both 32-bit (x86) and 64-bit (x64) Windows.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import base64
import hashlib
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import threading
from urllib.parse import urlparse, parse_qs
import webbrowser

APP_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("UDUPI_DB_PATH", str(APP_DIR / "udupi_pos.db")))
BACKUP_DIR = Path(os.environ.get("UDUPI_BACKUP_DIR", str(APP_DIR / "backups")))
STATIC_DIR = APP_DIR / "static"
PORT = int(os.environ.get("UDUPI_PORT", "8765"))

SESSION_IDLE_MINUTES = max(1, int(os.environ.get("UDUPI_SESSION_IDLE_MINUTES", "120")))
SESSION_MAX_HOURS = max(1, int(os.environ.get("UDUPI_SESSION_MAX_HOURS", "12")))
MAX_BACKUP_FILES = max(5, int(os.environ.get("UDUPI_MAX_BACKUPS", "30")))

CENT = Decimal("0.01")
WHOLE = Decimal("1")
HUNDRED = Decimal("100")

VALID_ROLES = {"admin", "cashier"}
VALID_ORDER_TYPES = {"Dine-In", "Takeaway", "Parcel"}

_DB_WRITE_LOCK = threading.RLock()


class ValidationError(ValueError):
    """Raised when request parameters or payloads fail strict validation."""


def money_round(val: Decimal) -> Decimal:
    return val.quantize(CENT, rounding=ROUND_HALF_UP)


def rupee_round(val: Decimal) -> Decimal:
    return val.quantize(WHOLE, rounding=ROUND_HALF_UP)


def parse_str(
    val,
    field: str,
    *,
    required: bool = False,
    max_len: int = 200,
    default: str = "",
) -> str:
    if val is None:
        if required:
            raise ValidationError(f"{field} is required")
        return default
    if not isinstance(val, str):
        raise ValidationError(f"{field} must be a string")
    cleaned = val.strip()
    if required and not cleaned:
        raise ValidationError(f"{field} cannot be empty")
    if len(cleaned) > max_len:
        raise ValidationError(f"{field} exceeds maximum length of {max_len}")
    return cleaned


def parse_int(
    val,
    field: str,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
    default: int | None = None,
) -> int:
    if val is None or val == "":
        if default is not None:
            return default
        raise ValidationError(f"{field} is required")
    if isinstance(val, bool) or isinstance(val, float):
        raise ValidationError(f"{field} must be an integer")
    if isinstance(val, int):
        num = val
    elif isinstance(val, str):
        s = val.strip()
        if not s or (s[0] in "+-" and not s[1:].isdigit()) or (s[0] not in "+-" and not s.isdigit()):
            raise ValidationError(f"{field} must be a valid integer")
        num = int(s)
    else:
        raise ValidationError(f"{field} must be an integer")

    if min_val is not None and num < min_val:
        raise ValidationError(f"{field} must be >= {min_val}")
    if max_val is not None and num > max_val:
        raise ValidationError(f"{field} must be <= {max_val}")
    return num


def parse_decimal(
    val,
    field: str,
    *,
    min_val: Decimal | None = None,
    max_val: Decimal | None = None,
    default: Decimal | None = None,
) -> Decimal:
    if val is None or val == "":
        if default is not None:
            return default
        raise ValidationError(f"{field} is required")
    if isinstance(val, bool):
        raise ValidationError(f"{field} must be a number")
    if isinstance(val, (int, float, Decimal)):
        raw = str(val)
    elif isinstance(val, str):
        raw = val.strip()
        if not raw:
            if default is not None:
                return default
            raise ValidationError(f"{field} is required")
    else:
        raise ValidationError(f"{field} must be a number")

    try:
        dec = Decimal(raw)
    except InvalidOperation as exc:
        raise ValidationError(f"{field} is not a valid number") from exc

    if not dec.is_finite():
        raise ValidationError(f"{field} must be a finite number")
    if min_val is not None and dec < min_val:
        raise ValidationError(f"{field} must be >= {min_val}")
    if max_val is not None and dec > max_val:
        raise ValidationError(f"{field} must be <= {max_val}")
    return dec


def parse_date_str(val, field: str) -> str:
    s = parse_str(val, field, required=True, max_len=10)
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError as exc:
        raise ValidationError(f"{field} must be in YYYY-MM-DD format") from exc
    return s


def validate_password_strength(password: str, field: str = "password") -> str:
    if not isinstance(password, str) or not password or password.strip() == "":
        raise ValidationError(f"{field} is required")
    if len(password) < 2:
        raise ValidationError(f"{field} must be at least 2 characters")
    if len(password) > 128:
        raise ValidationError(f"{field} is too long")
    if password == "admin123":
        raise ValidationError("Default insecure password 'admin123' is not allowed")
    return password


def calculate_bill_totals(lines_data: list[dict], discount_pct: Decimal) -> dict:
    """Compute bill line totals, discount, round-off, and net total using Decimal."""
    computed_lines = []
    subtotal = Decimal("0.00")

    for line in lines_data:
        qty = line["qty"]
        rate = line["rate"]
        line_base = money_round(rate * Decimal(qty))
        subtotal += line_base
        computed_lines.append(
            {
                "item_id": line["item_id"],
                "code": line["code"],
                "name": line["name"],
                "qty": qty,
                "rate": money_round(rate),
                "tax_rate": money_round(line["tax_rate"]),
                "line_base": line_base,
                "tax_amt": Decimal("0.00"),
                "line_total": line_base,
            }
        )

    discount_amt = money_round(subtotal * discount_pct / HUNDRED)
    if subtotal > Decimal("0.00") and discount_amt > Decimal("0.00"):
        running_disc = Decimal("0.00")
        for idx, cl in enumerate(computed_lines):
            if idx < len(computed_lines) - 1:
                line_disc = money_round(cl["line_base"] * discount_amt / subtotal)
                if running_disc + line_disc > discount_amt:
                    line_disc = discount_amt - running_disc
            else:
                line_disc = discount_amt - running_disc
            line_disc = max(Decimal("0.00"), min(cl["line_base"], line_disc))
            running_disc += line_disc
            cl["line_total"] = money_round(cl["line_base"] - line_disc)

    raw_total = subtotal - discount_amt
    total_amt = rupee_round(raw_total)
    round_off = money_round(total_amt - raw_total)

    return {
        "lines": computed_lines,
        "subtotal": money_round(subtotal),
        "discount_pct": money_round(discount_pct),
        "discount_amt": discount_amt,
        "tax_amt": Decimal("0.00"),
        "round_off": round_off,
        "total_amt": money_round(total_amt),
    }


def get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def open_conn():
    conn = get_conn()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_tx(conn: sqlite3.Connection):
    """Serialize write transactions across threads and SQLite connections."""
    with _DB_WRITE_LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def backup_database(reason: str = "manual") -> Path | None:
    """Create a consistent online SQLite backup using sqlite3.Connection.backup."""
    if not DB_PATH.exists():
        return None
    safe_reason = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in reason)[:32] or "manual"
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dest = BACKUP_DIR / f"udupi_pos_{stamp}_{safe_reason}.db"
    with _DB_WRITE_LOCK:
        src_conn = sqlite3.connect(DB_PATH, timeout=15.0)
        dst_conn = sqlite3.connect(dest)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

    backups = sorted(BACKUP_DIR.glob("udupi_pos_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in backups[MAX_BACKUP_FILES:]:
        try:
            old.unlink()
        except OSError:
            pass
    return dest


def list_backups() -> list[dict]:
    if not BACKUP_DIR.exists():
        return []
    files = sorted(BACKUP_DIR.glob("udupi_pos_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for f in files[:MAX_BACKUP_FILES]:
        st = f.stat()
        out.append(
            {
                "filename": f.name,
                "size_bytes": st.st_size,
                "created_at": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
    return out


def init_db() -> None:
    existed = DB_PATH.exists() and DB_PATH.stat().st_size > 0
    if existed:
        today_prefix = f"udupi_pos_{datetime.now().strftime('%Y%m%d')}_"
        has_today_startup_backup = BACKUP_DIR.exists() and any(
            p.name.startswith(today_prefix) and p.name.endswith("_startup.db")
            for p in BACKUP_DIR.glob("udupi_pos_*.db")
        )
        if not has_today_startup_backup:
            backup_database("startup")

    with open_conn() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        with _DB_WRITE_LOCK:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    id TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS company_profile (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    name TEXT NOT NULL DEFAULT 'Udupi Gardenia',
                    tagline TEXT NOT NULL DEFAULT 'Pure Veg Restaurant & Tiffin Centre',
                    address TEXT NOT NULL DEFAULT 'Main Road, Udupi',
                    phone TEXT NOT NULL DEFAULT '',
                    gstin TEXT NOT NULL DEFAULT '',
                    receipt_footer TEXT NOT NULL DEFAULT 'Thank you! Visit Again!',
                    payment_qr TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS item_groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    sort_order INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    group_id INTEGER REFERENCES item_groups(id) ON DELETE SET NULL,
                    price REAL NOT NULL DEFAULT 0,
                    tax_rate REAL NOT NULL DEFAULT 5.0,
                    is_blocked INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS waiters (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS tables_master (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    table_no TEXT NOT NULL UNIQUE,
                    section TEXT NOT NULL DEFAULT 'Main Hall',
                    seats INTEGER NOT NULL DEFAULT 4,
                    active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS payment_modes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS bills (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bill_no INTEGER NOT NULL,
                    bill_date TEXT NOT NULL,
                    bill_time TEXT NOT NULL,
                    order_type TEXT NOT NULL DEFAULT 'Dine-In',
                    table_no TEXT DEFAULT '',
                    waiter_name TEXT DEFAULT '',
                    payment_mode TEXT NOT NULL DEFAULT 'Cash',
                    subtotal REAL NOT NULL DEFAULT 0,
                    discount_pct REAL NOT NULL DEFAULT 0,
                    discount_amt REAL NOT NULL DEFAULT 0,
                    tax_amt REAL NOT NULL DEFAULT 0,
                    round_off REAL NOT NULL DEFAULT 0,
                    total_amt REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'PAID',
                    narration TEXT DEFAULT '',
                    closure_id INTEGER DEFAULT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS bill_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bill_id INTEGER NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
                    item_id INTEGER REFERENCES items(id) ON DELETE SET NULL,
                    item_code TEXT NOT NULL,
                    item_name TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    rate REAL NOT NULL,
                    tax_rate REAL NOT NULL DEFAULT 0,
                    tax_amt REAL NOT NULL DEFAULT 0,
                    line_total REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kot_no INTEGER NOT NULL,
                    kot_date TEXT NOT NULL,
                    kot_time TEXT NOT NULL,
                    table_no TEXT DEFAULT '',
                    waiter_name TEXT DEFAULT '',
                    order_type TEXT NOT NULL DEFAULT 'Dine-In',
                    items_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN'
                );

                CREATE TABLE IF NOT EXISTS daily_closures (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    close_date TEXT NOT NULL,
                    closed_at TEXT NOT NULL,
                    unlock_at TEXT NOT NULL DEFAULT '',
                    paid_bills INTEGER NOT NULL DEFAULT 0,
                    refund_bills INTEGER NOT NULL DEFAULT 0,
                    gross_sales REAL NOT NULL DEFAULT 0,
                    refund_amt REAL NOT NULL DEFAULT 0,
                    net_sales REAL NOT NULL DEFAULT 0,
                    payment_json TEXT NOT NULL DEFAULT '[]',
                    category_json TEXT NOT NULL DEFAULT '[]',
                    notes TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'cashier',
                    active INTEGER NOT NULL DEFAULT 1,
                    must_change_password INTEGER NOT NULL DEFAULT 0,
                    password_updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    role TEXT NOT NULL,
                    business_date TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL DEFAULT '',
                    csrf_token TEXT NOT NULL DEFAULT ''
                );
                """
            )

            # Safe column migrations for existing databases
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(daily_closures)").fetchall()]
            if "unlock_at" not in cols:
                conn.execute("ALTER TABLE daily_closures ADD COLUMN unlock_at TEXT NOT NULL DEFAULT ''")

            comp_cols = [r["name"] for r in conn.execute("PRAGMA table_info(company_profile)").fetchall()]
            if "payment_qr" not in comp_cols:
                conn.execute("ALTER TABLE company_profile ADD COLUMN payment_qr TEXT NOT NULL DEFAULT ''")
            if "thermal_printer" not in comp_cols:
                conn.execute("ALTER TABLE company_profile ADD COLUMN thermal_printer TEXT NOT NULL DEFAULT ''")
            if "print_paper_width" not in comp_cols:
                conn.execute("ALTER TABLE company_profile ADD COLUMN print_paper_width TEXT NOT NULL DEFAULT '80mm'")
            if "print_font_size" not in comp_cols:
                conn.execute("ALTER TABLE company_profile ADD COLUMN print_font_size INTEGER NOT NULL DEFAULT 11")
            if "print_feed_lines" not in comp_cols:
                conn.execute("ALTER TABLE company_profile ADD COLUMN print_feed_lines INTEGER NOT NULL DEFAULT 3")
            if "print_bold" not in comp_cols:
                conn.execute("ALTER TABLE company_profile ADD COLUMN print_bold INTEGER NOT NULL DEFAULT 0")
            bill_custom_cols = [
                ("print_font_family", "TEXT NOT NULL DEFAULT 'Consolas'"),
                ("print_line_height", "REAL NOT NULL DEFAULT 1.2"),
                ("print_margin_x", "INTEGER NOT NULL DEFAULT 2"),
                ("print_margin_top", "INTEGER NOT NULL DEFAULT 1"),
                ("bill_columns", "INTEGER NOT NULL DEFAULT 40"),
                ("bill_divider_char", "TEXT NOT NULL DEFAULT '-'"),
                ("bill_title", "TEXT NOT NULL DEFAULT ''"),
                ("show_tagline", "INTEGER NOT NULL DEFAULT 1"),
                ("show_address", "INTEGER NOT NULL DEFAULT 1"),
                ("show_phone", "INTEGER NOT NULL DEFAULT 1"),
                ("show_gstin", "INTEGER NOT NULL DEFAULT 1"),
                ("show_table_waiter", "INTEGER NOT NULL DEFAULT 1"),
                ("show_round_off", "INTEGER NOT NULL DEFAULT 1"),
                ("show_qr_on_bill", "INTEGER NOT NULL DEFAULT 1"),
                ("highlight_total", "INTEGER NOT NULL DEFAULT 1"),
            ]
            for col_name, col_def in bill_custom_cols:
                if col_name not in comp_cols:
                    conn.execute(f"ALTER TABLE company_profile ADD COLUMN {col_name} {col_def}")

            user_cols = [r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
            if "must_change_password" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
            if "password_updated_at" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN password_updated_at TEXT NOT NULL DEFAULT ''")

            sess_cols = [r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()]
            if "last_seen_at" not in sess_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN last_seen_at TEXT NOT NULL DEFAULT ''")
            if "expires_at" not in sess_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN expires_at TEXT NOT NULL DEFAULT ''")
            if "csrf_token" not in sess_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN csrf_token TEXT NOT NULL DEFAULT ''")

            # Add unique index for KOT numbering per day if no duplicates exist
            if not conn.execute(
                "SELECT 1 FROM schema_migrations WHERE id = 'm001_kot_unique_idx'"
            ).fetchone():
                dup = conn.execute(
                    "SELECT 1 FROM kots GROUP BY kot_date, kot_no HAVING COUNT(*) > 1 LIMIT 1"
                ).fetchone()
                if not dup:
                    conn.execute(
                        "CREATE UNIQUE INDEX IF NOT EXISTS idx_kots_date_no ON kots(kot_date, kot_no)"
                    )
                conn.execute(
                    "INSERT INTO schema_migrations (id, applied_at) VALUES (?, ?)",
                    ("m001_kot_unique_idx", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                )

            # Force password change if any existing user still uses legacy 'admin123'
            if not conn.execute(
                "SELECT 1 FROM schema_migrations WHERE id = 'm002_flag_legacy_default_pwd'"
            ).fetchone():
                for u in conn.execute("SELECT id, password_hash FROM users").fetchall():
                    ok, _ = verify_password("admin123", u["password_hash"])
                    if ok:
                        conn.execute(
                            "UPDATE users SET must_change_password = 1 WHERE id = ?",
                            (u["id"],),
                        )
                conn.execute(
                    "INSERT INTO schema_migrations (id, applied_at) VALUES (?, ?)",
                    ("m002_flag_legacy_default_pwd", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                )

            if not conn.execute(
                "SELECT 1 FROM schema_migrations WHERE id = 'm003_per_day_bill_no'"
            ).fetchone():
                bill_cols = [r["name"] for r in conn.execute("PRAGMA table_info(bills)").fetchall()]
                bills_sql = (
                    conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='bills'").fetchone()[0]
                    or ""
                )
                closures_sql = (
                    conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' AND name='daily_closures'"
                    ).fetchone()[0]
                    or ""
                )
                if "closure_id" not in bill_cols or "UNIQUE" in bills_sql.upper() or "UNIQUE" in closures_sql.upper():
                    conn.execute("PRAGMA foreign_keys = OFF")
                    try:
                        with write_tx(conn):
                            if "closure_id" not in bill_cols or "UNIQUE" in bills_sql.upper():
                                has_closure_col = "closure_id" in bill_cols
                                conn.execute(
                                    """
                                    CREATE TABLE bills_new (
                                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                                        bill_no INTEGER NOT NULL,
                                        bill_date TEXT NOT NULL,
                                        bill_time TEXT NOT NULL,
                                        order_type TEXT NOT NULL DEFAULT 'Dine-In',
                                        table_no TEXT DEFAULT '',
                                        waiter_name TEXT DEFAULT '',
                                        payment_mode TEXT NOT NULL DEFAULT 'Cash',
                                        subtotal REAL NOT NULL DEFAULT 0,
                                        discount_pct REAL NOT NULL DEFAULT 0,
                                        discount_amt REAL NOT NULL DEFAULT 0,
                                        tax_amt REAL NOT NULL DEFAULT 0,
                                        round_off REAL NOT NULL DEFAULT 0,
                                        total_amt REAL NOT NULL DEFAULT 0,
                                        status TEXT NOT NULL DEFAULT 'PAID',
                                        narration TEXT DEFAULT '',
                                        closure_id INTEGER DEFAULT NULL,
                                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                                    )
                                    """
                                )
                                sel_closure = "closure_id" if has_closure_col else "NULL"
                                conn.execute(
                                    f"""
                                    INSERT INTO bills_new (
                                        id, bill_no, bill_date, bill_time, order_type, table_no, waiter_name,
                                        payment_mode, subtotal, discount_pct, discount_amt, tax_amt,
                                        round_off, total_amt, status, narration, closure_id, created_at
                                    )
                                    SELECT
                                        id, bill_no, bill_date, bill_time, order_type, table_no, waiter_name,
                                        payment_mode, subtotal, discount_pct, discount_amt, tax_amt,
                                        round_off, total_amt, status, narration, {sel_closure}, created_at
                                    FROM bills
                                    """
                                )
                                conn.execute("DROP TABLE bills")
                                conn.execute("ALTER TABLE bills_new RENAME TO bills")
                            if "UNIQUE" in closures_sql.upper():
                                conn.execute(
                                    """
                                    CREATE TABLE daily_closures_new (
                                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                                        close_date TEXT NOT NULL,
                                        closed_at TEXT NOT NULL,
                                        unlock_at TEXT NOT NULL DEFAULT '',
                                        paid_bills INTEGER NOT NULL DEFAULT 0,
                                        refund_bills INTEGER NOT NULL DEFAULT 0,
                                        gross_sales REAL NOT NULL DEFAULT 0,
                                        refund_amt REAL NOT NULL DEFAULT 0,
                                        net_sales REAL NOT NULL DEFAULT 0,
                                        payment_json TEXT NOT NULL DEFAULT '[]',
                                        category_json TEXT NOT NULL DEFAULT '[]',
                                        notes TEXT DEFAULT ''
                                    )
                                    """
                                )
                                conn.execute(
                                    """
                                    INSERT INTO daily_closures_new (
                                        id, close_date, closed_at, unlock_at, paid_bills, refund_bills,
                                        gross_sales, refund_amt, net_sales, payment_json, category_json, notes
                                    )
                                    SELECT
                                        id, close_date, closed_at, unlock_at, paid_bills, refund_bills,
                                        gross_sales, refund_amt, net_sales, payment_json, category_json, notes
                                    FROM daily_closures
                                    """
                                )
                                conn.execute("DROP TABLE daily_closures")
                                conn.execute("ALTER TABLE daily_closures_new RENAME TO daily_closures")
                    finally:
                        conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_bills_date_no ON bills(bill_date, bill_no)")
                conn.execute(
                    "INSERT INTO schema_migrations (id, applied_at) VALUES (?, ?)",
                    ("m003_per_day_bill_no", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                )

            if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
                env_pw = os.environ.get("UDUPI_ADMIN_PASSWORD", "")
                if env_pw:
                    validate_password_strength(env_pw, "UDUPI_ADMIN_PASSWORD")
                    initial_pw = env_pw
                    must_change = 1 if os.environ.get("UDUPI_FORCE_PASSWORD_CHANGE") == "1" else 0
                else:
                    initial_pw = secrets.token_urlsafe(12)
                    must_change = 1
                    print("=" * 64)
                    print("INITIAL ADMIN ACCOUNT CREATED")
                    print(f"  Username : admin")
                    print(f"  Password : {initial_pw}")
                    print("  You will be required to change this password on first login.")
                    print("=" * 64)

                conn.execute(
                    """
                    INSERT INTO users (username, password_hash, role, must_change_password, password_updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        "admin",
                        hash_password(initial_pw),
                        "admin",
                        must_change,
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    ),
                )

            if conn.execute("SELECT COUNT(*) FROM company_profile").fetchone()[0] == 0:
                conn.execute(
                    "INSERT INTO company_profile (id, name, tagline) VALUES (1, 'Udupi Gardenia', 'Pure Veg Restaurant & Tiffin Centre')"
                )

            default_menu_file = APP_DIR / "default_menu.json"
            if (
                conn.execute("SELECT COUNT(*) FROM item_groups").fetchone()[0] == 0
                and conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
                and default_menu_file.exists()
            ):
                menu_data = json.loads(default_menu_file.read_text(encoding="utf-8"))
                for g_entry in menu_data:
                    g_cur = conn.execute(
                        "INSERT INTO item_groups (name, sort_order) VALUES (?, ?)",
                        (g_entry["group"], int(g_entry.get("sort_order", 0))),
                    )
                    gid = g_cur.lastrowid
                    conn.executemany(
                        "INSERT INTO items (code, name, group_id, price, tax_rate) VALUES (?, ?, ?, ?, ?)",
                        [
                            (str(code), str(name), gid, float(price), float(tax_rate))
                            for code, name, price, tax_rate in g_entry.get("items", [])
                        ],
                    )
            else:
                if conn.execute("SELECT COUNT(*) FROM item_groups").fetchone()[0] == 0:
                    groups = [
                        ("Tiffin & Dosa", 1),
                        ("Idli & Vada", 2),
                        ("Meals & Rice", 3),
                        ("Beverages", 4),
                        ("Sweets & Desserts", 5),
                        ("Chats & Snacks", 6),
                    ]
                    conn.executemany("INSERT INTO item_groups (name, sort_order) VALUES (?, ?)", groups)

                if conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0:
                    grp_map = {
                        row["name"]: row["id"]
                        for row in conn.execute("SELECT id, name FROM item_groups").fetchall()
                    }
                    seed_items = [
                        ("101", "Masala Dosa", grp_map["Tiffin & Dosa"], 85.0, 5.0),
                        ("102", "Plain Dosa", grp_map["Tiffin & Dosa"], 65.0, 5.0),
                        ("103", "Ghee Roast Dosa", grp_map["Tiffin & Dosa"], 110.0, 5.0),
                        ("104", "Set Dosa (3 Pcs)", grp_map["Tiffin & Dosa"], 80.0, 5.0),
                        ("105", "Rava Dosa", grp_map["Tiffin & Dosa"], 95.0, 5.0),
                        ("201", "Idli (2 Pcs)", grp_map["Idli & Vada"], 45.0, 5.0),
                        ("202", "Medu Vada (2 Pcs)", grp_map["Idli & Vada"], 55.0, 5.0),
                        ("203", "Idli Vada Combo", grp_map["Idli & Vada"], 70.0, 5.0),
                        ("204", "Khara Bath", grp_map["Idli & Vada"], 55.0, 5.0),
                        ("301", "South Indian Meals", grp_map["Meals & Rice"], 140.0, 5.0),
                        ("302", "Bisibele Bath", grp_map["Meals & Rice"], 80.0, 5.0),
                        ("303", "Curd Rice", grp_map["Meals & Rice"], 65.0, 5.0),
                        ("304", "Veg Pulao", grp_map["Meals & Rice"], 100.0, 5.0),
                        ("401", "Filter Coffee", grp_map["Beverages"], 30.0, 5.0),
                        ("402", "Masala Tea", grp_map["Beverages"], 25.0, 5.0),
                        ("403", "Badam Milk", grp_map["Beverages"], 45.0, 5.0),
                        ("404", "Fresh Lime Soda", grp_map["Beverages"], 45.0, 5.0),
                        ("501", "Kesari Bath", grp_map["Sweets & Desserts"], 50.0, 5.0),
                        ("502", "Gulab Jamun (2 Pcs)", grp_map["Sweets & Desserts"], 55.0, 5.0),
                        ("601", "Mangalore Buns (2 Pcs)", grp_map["Chats & Snacks"], 60.0, 5.0),
                    ]
                    conn.executemany(
                        "INSERT INTO items (code, name, group_id, price, tax_rate) VALUES (?, ?, ?, ?, ?)",
                        seed_items,
                    )

            if conn.execute("SELECT COUNT(*) FROM waiters").fetchone()[0] == 0:
                conn.executemany(
                    "INSERT INTO waiters (code, name) VALUES (?, ?)",
                    [("W1", "Ramesh"), ("W2", "Suresh"), ("W3", "Ganesh"), ("W4", "Mahesh")],
                )

            if conn.execute("SELECT COUNT(*) FROM tables_master").fetchone()[0] == 0:
                tables = [(f"T{i}", "Main Hall" if i <= 8 else "AC Hall", 4) for i in range(1, 13)]
                conn.executemany(
                    "INSERT INTO tables_master (table_no, section, seats) VALUES (?, ?, ?)",
                    tables,
                )

            if conn.execute("SELECT COUNT(*) FROM payment_modes").fetchone()[0] == 0:
                conn.executemany(
                    "INSERT INTO payment_modes (name) VALUES (?)",
                    [("Cash",), ("UPI",), ("Card",), ("Coupon",)],
                )


def hash_password(password: str, salt: str | None = None) -> str:
    salt_bytes = bytes.fromhex(salt) if salt else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_bytes, 120_000)
    return f"pbkdf2${salt_bytes.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> tuple[bool, bool]:
    """Return (is_valid, needs_upgrade)."""
    if stored_hash.startswith("pbkdf2$"):
        _, salt_hex, dk_hex = stored_hash.split("$", 2)
        cand = hash_password(password, salt_hex)
        return secrets.compare_digest(cand, stored_hash), False
    legacy = hashlib.sha256(password.encode("utf-8")).hexdigest()
    return secrets.compare_digest(legacy, stored_hash), True


def get_business_date(dt: datetime | None = None) -> str:
    now = dt or datetime.now()
    return now.strftime("%Y-%m-%d")


def get_unlock_at(dt: datetime | None = None) -> str:
    return ""


def list_windows_printers() -> list[str]:
    """Return installed Windows printer names using winspool.drv, or [] on non-Windows."""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    winspool = ctypes.WinDLL("winspool.drv")
    PRINTER_ENUM_LOCAL = 0x00000002
    PRINTER_ENUM_CONNECTIONS = 0x00000004

    class PRINTER_INFO_4(ctypes.Structure):
        _fields_ = [
            ("pPrinterName", wintypes.LPWSTR),
            ("pServerName", wintypes.LPWSTR),
            ("Attributes", wintypes.DWORD),
        ]

    needed = wintypes.DWORD(0)
    returned = wintypes.DWORD(0)
    flags = PRINTER_ENUM_LOCAL | PRINTER_ENUM_CONNECTIONS
    winspool.EnumPrintersW(flags, None, 4, None, 0, ctypes.byref(needed), ctypes.byref(returned))
    if needed.value == 0:
        return []
    buf = (ctypes.c_byte * needed.value)()
    if not winspool.EnumPrintersW(flags, None, 4, buf, needed.value, ctypes.byref(needed), ctypes.byref(returned)):
        return []
    arr = ctypes.cast(buf, ctypes.POINTER(PRINTER_INFO_4))
    return [arr[i].pPrinterName for i in range(returned.value) if arr[i].pPrinterName]


_VIRTUAL_PRINTER_PREFIXES = (
    "microsoft print to pdf",
    "microsoft xps",
    "onenote",
    "send to onenote",
    "fax",
    "adobe pdf",
    "foxit",
    "cutepdf",
)
_THERMAL_KEYWORDS = (
    "thermal",
    "receipt",
    "pos",
    "80mm",
    "58mm",
    "epson",
    "tm-",
    "xp-",
    "xprinter",
    "tvs",
    "bixolon",
    "star",
    "rongta",
    "everycom",
    "rugtek",
    "retsol",
)


def _is_virtual_printer(name: str) -> bool:
    low = (name or "").strip().lower()
    return not low or any(low.startswith(p) or p in low for p in _VIRTUAL_PRINTER_PREFIXES)


def get_default_windows_printer() -> str:
    """Return the Windows default printer name, or '' if unavailable."""
    if os.name != "nt":
        return ""
    import ctypes
    from ctypes import wintypes

    winspool = ctypes.WinDLL("winspool.drv")
    size = wintypes.DWORD(0)
    winspool.GetDefaultPrinterW(None, ctypes.byref(size))
    if size.value <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(size.value)
    if winspool.GetDefaultPrinterW(buf, ctypes.byref(size)):
        return buf.value
    return ""


def auto_select_thermal_printer() -> str:
    """Auto-detect the connected physical/thermal printer on Windows, ignoring virtual PDF/OneNote printers."""
    default_p = get_default_windows_printer()
    if default_p and not _is_virtual_printer(default_p):
        return default_p
    physical = [p for p in list_windows_printers() if not _is_virtual_printer(p)]
    if not physical:
        return ""
    for p in physical:
        low = p.lower()
        if any(k in low for k in _THERMAL_KEYWORDS):
            return p
    return physical[0]


def _otsu_threshold(gray_img) -> int:
    """Compute Otsu bimodal threshold for crisp monochrome QR rasterization."""
    hist = gray_img.histogram()
    total = sum(hist)
    if total <= 0:
        return 128
    sum_total = sum(i * h for i, h in enumerate(hist))
    sum_b = 0
    w_b = 0
    max_var = -1.0
    threshold = 128
    for i, h in enumerate(hist):
        w_b += h
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += i * h
        m_b = sum_b / w_b
        m_f = (sum_total - sum_b) / w_f
        var_between = w_b * w_f * (m_b - m_f) ** 2
        if var_between > max_var:
            max_var = var_between
            threshold = i
    return threshold


def _qr_data_url_to_escpos(payment_qr: str, paper_width: str = "80mm") -> bytes:
    """Convert a data:image/* payment QR code into centered ESC/POS GS v 0 raster bytes."""
    if not payment_qr or "," not in payment_qr or not payment_qr.startswith("data:image/"):
        return b""
    try:
        header, b64_data = payment_qr.split(",", 1)
        if ";base64" not in header:
            return b""
        raw_bytes = base64.b64decode("".join(b64_data.split()), validate=True)
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(raw_bytes)) as opened:
            img = ImageOps.exif_transpose(opened)
            if img.mode in ("RGBA", "LA") or "transparency" in img.info:
                rgba = img.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                gray = bg.convert("L")
            else:
                gray = img.convert("L")

        canvas_w = 200 if paper_width == "58mm" else 256
        quiet = 8
        inner_w = canvas_w - (quiet * 2)
        inner_h = max(32, min(320, round(gray.height * inner_w / max(1, gray.width))))
        resample = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
        resized = gray.resize((inner_w, inner_h), resample)
        thresh = _otsu_threshold(resized)
        canvas_h = inner_h + (quiet * 2)
        canvas = Image.new("L", (canvas_w, canvas_h), 255)
        canvas.paste(resized, (quiet, quiet))
        mono = canvas.point(lambda p: 255 if p < thresh else 0, mode="1")
        raster_data = mono.tobytes()
    except Exception:
        return b""

    x_bytes = canvas_w // 8
    y_dots = canvas_h
    raster_cmd = (
        b"\x1d\x76\x30\x00"
        + bytes([x_bytes & 0xFF, (x_bytes >> 8) & 0xFF, y_dots & 0xFF, (y_dots >> 8) & 0xFF])
        + raster_data
    )
    return b"\n\x1ba\x01\x1d!\x00\x1bE\x01SCAN TO PAY (UPI)\n\x1bE\x00" + raster_cmd + b"\n\x1ba\x00"


def _build_escpos_payload(
    text: str,
    *,
    paper_width: str = "80mm",
    font_size: int = 11,
    feed_lines: int = 3,
    bold: bool = False,
    highlight_total: bool = True,
    qr_data_url: str = "",
) -> bytes:
    """Build raw ESC/POS bytes for receipt text, print layout settings, optional QR, and auto-cut."""
    use_condensed = font_size <= 9 or (paper_width == "58mm" and font_size <= 12)
    font_cmd = b"\x1bM\x01" if use_condensed else b"\x1bM\x00"
    size_cmd = b"\x1d!\x11" if font_size >= 15 else (b"\x1d!\x01" if font_size >= 13 else b"\x1d!\x00")
    bold_cmd = b"\x1bE\x01" if bold else b"\x1bE\x00"
    feed_cmd = b"\n" * max(0, min(10, int(feed_lines)))
    trimmed = text.rstrip("\r\n")
    raw_lines = trimmed.splitlines()
    if highlight_total and raw_lines:
        chunks = []
        for idx, line in enumerate(raw_lines):
            encoded = line.encode("cp437", errors="replace")
            suffix = b"\n" if idx < len(raw_lines) - 1 else b""
            if line.lstrip().startswith(("NET TOTAL", "NET SALES")):
                # Double-height bold without doubling character width avoids wrapping on thermal rolls
                chunks.append(b"\x1bE\x01\x1d!\x01" + encoded + suffix + size_cmd + bold_cmd)
            else:
                chunks.append(encoded + suffix)
        body_bytes = b"".join(chunks)
    else:
        body_bytes = trimmed.encode("cp437", errors="replace")
    qr_bytes = _qr_data_url_to_escpos(qr_data_url, paper_width=paper_width) if qr_data_url else b""
    return (
        b"\x1b@"
        + font_cmd
        + size_cmd
        + bold_cmd
        + body_bytes
        + qr_bytes
        + feed_cmd
        + b"\x1dV\x42\x00"
    )


def raw_print_thermal(
    printer_name: str,
    text: str,
    *,
    paper_width: str = "80mm",
    font_size: int = 11,
    feed_lines: int = 3,
    bold: bool = False,
    highlight_total: bool = True,
    qr_data_url: str = "",
) -> None:
    """Send raw ESC/POS receipt text and auto-cut command directly to a Windows thermal printer."""
    if os.name != "nt":
        raise ValidationError("Direct raw thermal printing is only supported on Windows")
    import ctypes
    from ctypes import wintypes

    winspool = ctypes.WinDLL("winspool.drv")

    class DOC_INFO_1(ctypes.Structure):
        _fields_ = [
            ("pDocName", wintypes.LPWSTR),
            ("pOutputFile", wintypes.LPWSTR),
            ("pDatatype", wintypes.LPWSTR),
        ]

    h_printer = wintypes.HANDLE()
    if not winspool.OpenPrinterW(printer_name, ctypes.byref(h_printer), None):
        raise ValidationError(f"Could not open printer: {printer_name}")

    try:
        doc_info = DOC_INFO_1("Udupi POS Receipt", None, "RAW")
        job_id = winspool.StartDocPrinterW(h_printer, 1, ctypes.byref(doc_info))
        if job_id <= 0:
            raise ValidationError(f"Failed to start print job on {printer_name}")
        try:
            winspool.StartPagePrinter(h_printer)
            payload = _build_escpos_payload(
                text,
                paper_width=paper_width,
                font_size=font_size,
                feed_lines=feed_lines,
                bold=bold,
                highlight_total=highlight_total,
                qr_data_url=qr_data_url,
            )
            written = wintypes.DWORD(0)
            if not winspool.WritePrinter(h_printer, payload, len(payload), ctypes.byref(written)):
                raise ValidationError(f"Failed to write to printer: {printer_name}")
            winspool.EndPagePrinter(h_printer)
        finally:
            winspool.EndDocPrinter(h_printer)
    finally:
        winspool.ClosePrinter(h_printer)


def _parse_item_import_line(line: str, default_group: str | None) -> tuple[str | None, str, str, str | None] | None:
    """Parse one item line into (code, name, price_str, group_name), or None for headers."""
    if line.startswith("- ") or line.startswith("* "):
        line = line[2:].strip()

    sep = next((c for c in ("\t", "|", ",") if c in line), None)
    if sep:
        parts = [p.strip() for p in line.split(sep)]
        if len(parts) < 2:
            raise ValidationError("unrecognized format")
        if len(parts) == 2:
            code, name, price_str, grp_name = None, parts[0], parts[1], default_group
        elif len(parts) == 3:
            try:
                parse_decimal(parts[1], "price", min_val=Decimal("0"))
                code, name, price_str, grp_name = None, parts[0], parts[1], parts[2] or default_group
            except ValidationError:
                code, name, price_str, grp_name = parts[0], parts[1], parts[2], default_group
        else:
            code, name, price_str, grp_name = parts[0], parts[1], parts[2], parts[3] or default_group
        if name.lower() in ("name", "item", "item name") and price_str.lower() in ("price", "rate"):
            return None
        return code, name, price_str, grp_name

    if ":" in line:
        left, right = line.rsplit(":", 1)
        return None, left.strip(), right.strip(), default_group

    raise ValidationError("unrecognized format")


def _import_items_from_text(
    conn: sqlite3.Connection, raw_text: str, default_group_id: int | None
) -> dict:
    """Bulk-import or update menu items and groups from plain-text or delimited lines."""
    existing_groups = {
        row["name"].strip().lower(): row["id"]
        for row in conn.execute("SELECT id, name FROM item_groups").fetchall()
    }
    next_sort = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM item_groups").fetchone()[0] + 1
    existing_by_code = {
        row["code"].strip().lower(): row["id"]
        for row in conn.execute("SELECT id, code FROM items").fetchall()
    }
    existing_by_name = {
        row["name"].strip().lower(): row["id"]
        for row in conn.execute("SELECT id, name FROM items").fetchall()
    }
    max_num_code = max(
        (int(c) for (c,) in conn.execute("SELECT code FROM items").fetchall() if str(c).isdigit()),
        default=0,
    )

    current_group = None
    inserted = 0
    updated = 0
    errors: list[str] = []

    with write_tx(conn):
        for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
            line = raw_line.strip()
            if not line or (line.startswith("# ") and not line.startswith("##")):
                continue
            if line.startswith("##"):
                heading = line.lstrip("#").strip()
                if "(" in heading and heading.endswith(")"):
                    heading = heading[: heading.rfind("(")].strip()
                if heading:
                    current_group = heading
                continue

            try:
                parsed = _parse_item_import_line(line, current_group)
                if parsed is None:
                    continue
                code, name, price_str, grp_name = parsed
                name_clean = parse_str(name, "name", required=True, max_len=120)
                price_val = money_round(
                    parse_decimal(price_str, "price", min_val=Decimal("0"), max_val=Decimal("1000000"))
                )
                code_clean = parse_str(code, "code", required=True, max_len=32) if code else None
            except ValidationError as e:
                errors.append(f"Line {line_no}: {e}")
                continue

            target_gid = default_group_id
            if grp_name:
                g_key = grp_name.strip().lower()
                if g_key not in existing_groups:
                    g_clean = parse_str(grp_name, "group", required=True, max_len=80)
                    g_cur = conn.execute(
                        "INSERT INTO item_groups (name, sort_order) VALUES (?, ?)",
                        (g_clean, next_sort),
                    )
                    existing_groups[g_key] = g_cur.lastrowid
                    next_sort += 1
                target_gid = existing_groups[g_key]

            target_id = None
            if code_clean and code_clean.lower() in existing_by_code:
                target_id = existing_by_code[code_clean.lower()]
            elif not code_clean and name_clean.lower() in existing_by_name:
                target_id = existing_by_name[name_clean.lower()]

            if target_id is not None:
                conn.execute(
                    "UPDATE items SET name = ?, group_id = COALESCE(?, group_id), price = ? WHERE id = ?",
                    (name_clean, target_gid, float(price_val), target_id),
                )
                updated += 1
            else:
                if not code_clean:
                    max_num_code += 1
                    while str(max_num_code).lower() in existing_by_code:
                        max_num_code += 1
                    code_clean = str(max_num_code)
                i_cur = conn.execute(
                    "INSERT INTO items (code, name, group_id, price, tax_rate, is_blocked) VALUES (?, ?, ?, ?, 5.0, 0)",
                    (code_clean, name_clean, target_gid, float(price_val)),
                )
                existing_by_code[code_clean.lower()] = i_cur.lastrowid
                existing_by_name[name_clean.lower()] = i_cur.lastrowid
                inserted += 1

    return {"inserted": inserted, "updated": updated, "errors": errors[:20]}


def _compute_open_day_summary(
    conn: sqlite3.Connection, target_date: str, *, include_closed: bool = False
) -> tuple[dict, list[dict], list[dict]]:
    """Summarize bills, payment modes, and categories for target_date (open-only or full day)."""
    closure_clause = "" if include_closed else " AND closure_id IS NULL"
    b_closure_clause = "" if include_closed else " AND b.closure_id IS NULL"
    summary = dict(
        conn.execute(
            f"""
            SELECT
                COUNT(CASE WHEN status = 'PAID' THEN 1 END) AS paid_bills,
                COUNT(CASE WHEN status = 'REFUND' THEN 1 END) AS refund_bills,
                COALESCE(SUM(CASE WHEN status = 'PAID' THEN total_amt ELSE 0 END), 0) AS gross_sales,
                COALESCE(SUM(CASE WHEN status = 'REFUND' THEN total_amt ELSE 0 END), 0) AS refund_amt
            FROM bills WHERE bill_date = ?{closure_clause}
            """,
            (target_date,),
        ).fetchone()
    )
    gross_dec = money_round(Decimal(str(summary["gross_sales"])))
    refund_dec = money_round(Decimal(str(summary["refund_amt"])))
    summary["gross_sales"] = float(gross_dec)
    summary["refund_amt"] = float(refund_dec)
    summary["net_sales"] = float(money_round(gross_dec - refund_dec))

    by_payment = rows_to_dicts(
        conn.execute(
            f"""
            SELECT payment_mode, COUNT(*) AS count, COALESCE(SUM(total_amt), 0) AS total
            FROM bills WHERE status = 'PAID' AND bill_date = ?{closure_clause}
            GROUP BY payment_mode
            """,
            (target_date,),
        ).fetchall()
    )
    by_category = rows_to_dicts(
        conn.execute(
            f"""
            SELECT
                COALESCE(g.name, 'Uncategorized') AS category,
                SUM(bi.qty) AS qty,
                COALESCE(SUM(bi.line_total), 0) AS amount
            FROM bill_items bi
            JOIN bills b ON b.id = bi.bill_id
            LEFT JOIN items i ON i.id = bi.item_id
            LEFT JOIN item_groups g ON g.id = i.group_id
            WHERE b.status = 'PAID' AND b.bill_date = ?{b_closure_clause}
            GROUP BY category
            ORDER BY amount DESC
            """,
            (target_date,),
        ).fetchall()
    )
    return summary, by_payment, by_category


def get_active_lock(conn: sqlite3.Connection) -> dict | None:
    return None


def rows_to_dicts(rows) -> list[dict]:
    return [dict(r) for r in rows]


def _parse_ts(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


class POSHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC_DIR), **kwargs)

    def log_message(self, format, *args):
        pass  # Keep console clean

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        if getattr(self, "_is_api", False):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _drain_request_body(self) -> None:
        if getattr(self, "_body_read", False):
            return
        self._body_read = True
        raw_len = (self.headers.get("Content-Length") or "").strip()
        if raw_len.isdigit():
            length = int(raw_len)
            if 0 < length <= 65536:
                try:
                    self.rfile.read(length)
                except OSError:
                    pass

    def _send_json(self, data, status: int = 200) -> None:
        self._drain_request_body()
        self._is_api = True
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        raw_len = self.headers.get("Content-Length", "0").strip()
        if not raw_len.isdigit():
            raise ValidationError("Invalid Content-Length header")
        length = int(raw_len)
        if length < 0 or length > 5 * 1024 * 1024:
            raise ValidationError("Payload too large")
        self._body_read = True
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError(f"Invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValidationError("JSON body must be an object")
        return parsed

    def _verify_csrf(self, session: dict | None = None, *, require_session_csrf: bool = False) -> str | None:
        """Validate Origin, Referer, Sec-Fetch-Site, Content-Type, and session CSRF token."""
        host = (self.headers.get("Host") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip()
        referer = (self.headers.get("Referer") or "").strip()
        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()

        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return "Cross-site request blocked"

        if origin:
            parsed_origin = urlparse(origin)
            if parsed_origin.scheme not in ("http", "https") or parsed_origin.netloc.lower() != host:
                return "Origin mismatch"
        elif referer:
            parsed_ref = urlparse(referer)
            if parsed_ref.netloc and parsed_ref.netloc.lower() != host:
                return "Referer mismatch"

        if self.command in ("POST", "PUT", "PATCH", "DELETE"):
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return "Content-Type must be application/json"

        if require_session_csrf:
            if not session:
                return "Authentication required"
            req_csrf = (self.headers.get("X-CSRF-Token") or "").strip()
            expected_csrf = session.get("csrf_token") or ""
            if not req_csrf or not expected_csrf or not secrets.compare_digest(req_csrf, expected_csrf):
                return "Invalid or missing CSRF token"

        return None

    def _get_session(self, conn: sqlite3.Connection, *, touch: bool = True) -> dict | None:
        token = self.headers.get("X-Auth-Token", "").strip()
        if not token:
            return None
        row = conn.execute(
            """
            SELECT s.*, u.active AS user_active, u.must_change_password
            FROM sessions s
            JOIN users u ON u.username = s.username
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
        if not row:
            return None

        now = datetime.now()
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")

        expired = False
        if row["user_active"] != 1:
            expired = True
        elif row["business_date"] != get_business_date(now):
            expired = True
        else:
            exp_dt = _parse_ts(row["expires_at"])
            last_dt = _parse_ts(row["last_seen_at"]) or _parse_ts(row["created_at"])
            if not exp_dt or now > exp_dt:
                expired = True
            elif not last_dt or now > last_dt + timedelta(minutes=SESSION_IDLE_MINUTES):
                expired = True

        if expired:
            with write_tx(conn):
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            return None

        if touch:
            last_dt = _parse_ts(row["last_seen_at"])
            if not last_dt or (now - last_dt).total_seconds() >= 30:
                with write_tx(conn):
                    conn.execute("UPDATE sessions SET last_seen_at = ? WHERE token = ?", (now_str, token))

        return {
            "token": row["token"],
            "username": row["username"],
            "role": row["role"],
            "business_date": row["business_date"],
            "created_at": row["created_at"],
            "last_seen_at": now_str if touch else row["last_seen_at"],
            "expires_at": row["expires_at"],
            "csrf_token": row["csrf_token"],
            "must_change_password": bool(row["must_change_password"]),
        }

    def _require_auth(
        self,
        conn: sqlite3.Connection,
        *,
        roles: set[str] | None = None,
        allow_password_change_pending: bool = False,
        require_csrf: bool = False,
    ) -> dict | None:
        session = self._get_session(conn)
        if not session:
            self._send_json({"error": "Authentication required"}, 401)
            return None
        if require_csrf:
            csrf_err = self._verify_csrf(session, require_session_csrf=True)
            if csrf_err:
                self._send_json({"error": csrf_err}, 403)
                return None
        if not allow_password_change_pending and session["must_change_password"]:
            self._send_json(
                {
                    "error": "Password change required before continuing.",
                    "must_change_password": True,
                },
                403,
            )
            return None
        if roles is not None and session["role"] not in roles:
            self._send_json({"error": "Insufficient permissions for this operation"}, 403)
            return None
        return session

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/api/auth-status":
            with open_conn() as conn:
                company = dict(
                    conn.execute("SELECT name, tagline, address FROM company_profile WHERE id = 1").fetchone()
                )
                lock_row = get_active_lock(conn)
                session = self._get_session(conn)
                public_session = None
                if session:
                    public_session = {
                        "username": session["username"],
                        "role": session["role"],
                        "business_date": session["business_date"],
                        "expires_at": session["expires_at"],
                        "csrf_token": session["csrf_token"],
                        "must_change_password": session["must_change_password"],
                    }
            return self._send_json(
                {
                    "company": company,
                    "business_date": get_business_date(),
                    "is_day_closed": bool(lock_row),
                    "closed_info": {"unlock_at": lock_row["unlock_at"]} if lock_row else None,
                    "session": public_session,
                }
            )

        if path == "/api/printers":
            with open_conn() as conn:
                if not self._require_auth(conn, roles=VALID_ROLES):
                    return
            return self._send_json(
                {
                    "printers": list_windows_printers(),
                    "default_printer": get_default_windows_printer(),
                    "auto_printer": auto_select_thermal_printer(),
                }
            )

        if path == "/api/bootstrap":
            with open_conn() as conn:
                session = self._require_auth(conn, roles=VALID_ROLES)
                if not session:
                    return
                company = dict(conn.execute("SELECT * FROM company_profile WHERE id = 1").fetchone())
                company["auto_thermal_printer"] = auto_select_thermal_printer()
                groups = rows_to_dicts(conn.execute("SELECT * FROM item_groups ORDER BY sort_order, name").fetchall())
                items = rows_to_dicts(
                    conn.execute(
                        """
                        SELECT i.*, g.name AS group_name
                        FROM items i
                        LEFT JOIN item_groups g ON g.id = i.group_id
                        ORDER BY COALESCE(g.sort_order, 9999), COALESCE(g.name, 'ZZZ'), i.id
                        """
                    ).fetchall()
                )
                waiters = rows_to_dicts(conn.execute("SELECT * FROM waiters WHERE active = 1 ORDER BY code").fetchall())
                tables = rows_to_dicts(conn.execute("SELECT * FROM tables_master WHERE active = 1 ORDER BY id").fetchall())
                payment_modes = rows_to_dicts(
                    conn.execute("SELECT * FROM payment_modes WHERE active = 1 ORDER BY id").fetchall()
                )
                today_str = get_business_date()
                next_bill = (
                    conn.execute(
                        "SELECT COALESCE(MAX(bill_no), 0) FROM bills WHERE bill_date = ? AND closure_id IS NULL",
                        (today_str,),
                    ).fetchone()[0]
                    or 0
                ) + 1
                today_summary = dict(
                    conn.execute(
                        """
                        SELECT
                            COUNT(CASE WHEN status = 'PAID' THEN 1 END) AS paid_bills,
                            COUNT(CASE WHEN status = 'REFUND' THEN 1 END) AS refund_bills,
                            COALESCE(SUM(CASE WHEN status = 'PAID' THEN total_amt ELSE 0 END), 0) AS gross_sales,
                            COALESCE(SUM(CASE WHEN status = 'REFUND' THEN total_amt ELSE 0 END), 0) AS refund_amt
                        FROM bills WHERE bill_date = ? AND closure_id IS NULL
                        """,
                        (today_str,),
                    ).fetchone()
                )
                lock_row = get_active_lock(conn)
                users = (
                    rows_to_dicts(
                        conn.execute(
                            "SELECT id, username, role, active, must_change_password FROM users ORDER BY id"
                        ).fetchall()
                    )
                    if session["role"] == "admin"
                    else []
                )
                safe_session = {
                    "username": session["username"],
                    "role": session["role"],
                    "business_date": session["business_date"],
                    "expires_at": session["expires_at"],
                    "csrf_token": session["csrf_token"],
                    "must_change_password": session["must_change_password"],
                }
            return self._send_json(
                {
                    "company": company,
                    "groups": groups,
                    "items": items,
                    "waiters": waiters,
                    "tables": tables,
                    "payment_modes": payment_modes,
                    "next_bill_no": next_bill,
                    "today": today_summary,
                    "business_date": today_str,
                    "is_day_closed": bool(lock_row),
                    "closed_info": {"unlock_at": lock_row["unlock_at"]} if lock_row else None,
                    "session": safe_session,
                    "users": users,
                }
            )

        if path == "/api/bills":
            raw_date = qs.get("date", [None])[0]
            try:
                bill_date = parse_date_str(raw_date, "date") if raw_date else None
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)
            with open_conn() as conn:
                if not self._require_auth(conn, roles=VALID_ROLES):
                    return
                if bill_date:
                    bills = rows_to_dicts(
                        conn.execute(
                            "SELECT * FROM bills WHERE bill_date = ? ORDER BY id DESC",
                            (bill_date,),
                        ).fetchall()
                    )
                else:
                    bills = rows_to_dicts(
                        conn.execute("SELECT * FROM bills ORDER BY id DESC LIMIT 200").fetchall()
                    )
            return self._send_json({"bills": bills})

        if path.startswith("/api/bills/"):
            bill_no_str = path.split("/")[-1]
            if not bill_no_str.isdigit():
                return self._send_json({"error": "Invalid bill number"}, 400)
            raw_id = qs.get("id", [None])[0]
            raw_date = qs.get("date", [None])[0]
            try:
                bill_id = parse_int(raw_id, "id", min_val=1) if raw_id else None
                bill_date = parse_date_str(raw_date, "date") if raw_date else None
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)
            with open_conn() as conn:
                if not self._require_auth(conn, roles=VALID_ROLES):
                    return
                if bill_id is not None:
                    bill = conn.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone()
                elif bill_date is not None:
                    bill = conn.execute(
                        "SELECT * FROM bills WHERE bill_no = ? AND bill_date = ? ORDER BY id DESC LIMIT 1",
                        (int(bill_no_str), bill_date),
                    ).fetchone()
                else:
                    bill = conn.execute(
                        "SELECT * FROM bills WHERE bill_no = ? ORDER BY id DESC LIMIT 1",
                        (int(bill_no_str),),
                    ).fetchone()
                if not bill:
                    return self._send_json({"error": "Bill not found"}, 404)
                items = rows_to_dicts(
                    conn.execute("SELECT * FROM bill_items WHERE bill_id = ?", (bill["id"],)).fetchall()
                )
            return self._send_json({"bill": dict(bill), "items": items})

        if path == "/api/reports/sales":
            try:
                from_date = parse_date_str(
                    qs.get("from", [date.today().replace(day=1).isoformat()])[0], "from"
                )
                to_date = parse_date_str(qs.get("to", [date.today().isoformat()])[0], "to")
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)
            category_id = qs.get("category_id", ["ALL"])[0]
            if category_id != "ALL" and not category_id.isdigit():
                return self._send_json({"error": "Invalid category_id"}, 400)
            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}):
                    return
                daily = rows_to_dicts(
                    conn.execute(
                        """
                        SELECT
                            bill_date,
                            COUNT(CASE WHEN status = 'PAID' THEN 1 END) AS bills,
                            COALESCE(SUM(CASE WHEN status = 'PAID' THEN total_amt ELSE 0 END), 0) AS sales,
                            COALESCE(SUM(CASE WHEN status = 'REFUND' THEN total_amt ELSE 0 END), 0) AS refund,
                            COALESCE(SUM(CASE WHEN status = 'PAID' THEN total_amt ELSE -total_amt END), 0) AS net_sales
                        FROM bills
                        WHERE bill_date BETWEEN ? AND ?
                        GROUP BY bill_date
                        ORDER BY bill_date ASC
                        """,
                        (from_date, to_date),
                    ).fetchall()
                )
                by_payment = rows_to_dicts(
                    conn.execute(
                        """
                        SELECT payment_mode, COUNT(*) AS count, COALESCE(SUM(total_amt), 0) AS total
                        FROM bills
                        WHERE status = 'PAID' AND bill_date BETWEEN ? AND ?
                        GROUP BY payment_mode
                        """,
                        (from_date, to_date),
                    ).fetchall()
                )
                by_category = rows_to_dicts(
                    conn.execute(
                        """
                        SELECT
                            COALESCE(g.id, 0) AS category_id,
                            COALESCE(g.name, 'Uncategorized') AS category,
                            SUM(bi.qty) AS qty,
                            COALESCE(SUM(bi.line_total), 0) AS amount
                        FROM bill_items bi
                        JOIN bills b ON b.id = bi.bill_id
                        LEFT JOIN items i ON i.id = bi.item_id
                        LEFT JOIN item_groups g ON g.id = i.group_id
                        WHERE b.status = 'PAID' AND b.bill_date BETWEEN ? AND ?
                        GROUP BY g.id, category
                        ORDER BY amount DESC
                        """,
                        (from_date, to_date),
                    ).fetchall()
                )
                if category_id != "ALL":
                    top_items = rows_to_dicts(
                        conn.execute(
                            """
                            SELECT
                                bi.item_code,
                                bi.item_name,
                                COALESCE(g.name, 'Uncategorized') AS category,
                                SUM(bi.qty) AS qty,
                                SUM(bi.line_total) AS amount
                            FROM bill_items bi
                            JOIN bills b ON b.id = bi.bill_id
                            LEFT JOIN items i ON i.id = bi.item_id
                            LEFT JOIN item_groups g ON g.id = i.group_id
                            WHERE b.status = 'PAID' AND b.bill_date BETWEEN ? AND ? AND g.id = ?
                            GROUP BY bi.item_code, bi.item_name, category
                            ORDER BY amount DESC
                            """,
                            (from_date, to_date, int(category_id)),
                        ).fetchall()
                    )
                else:
                    top_items = rows_to_dicts(
                        conn.execute(
                            """
                            SELECT
                                bi.item_code,
                                bi.item_name,
                                COALESCE(g.name, 'Uncategorized') AS category,
                                SUM(bi.qty) AS qty,
                                SUM(bi.line_total) AS amount
                            FROM bill_items bi
                            JOIN bills b ON b.id = bi.bill_id
                            LEFT JOIN items i ON i.id = bi.item_id
                            LEFT JOIN item_groups g ON g.id = i.group_id
                            WHERE b.status = 'PAID' AND b.bill_date BETWEEN ? AND ?
                            GROUP BY bi.item_code, bi.item_name, category
                            ORDER BY amount DESC
                            """,
                            (from_date, to_date),
                        ).fetchall()
                    )
            return self._send_json(
                {
                    "from": from_date,
                    "to": to_date,
                    "daily": daily,
                    "by_payment": by_payment,
                    "by_category": by_category,
                    "top_items": top_items,
                }
            )

        if path == "/api/daily-close":
            try:
                target_date = parse_date_str(
                    qs.get("date", [get_business_date()])[0], "date"
                )
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)
            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}):
                    return
                active_lock = get_active_lock(conn)
                summary, by_payment, by_category = _compute_open_day_summary(conn, target_date)
                full_summary, full_by_payment, full_by_category = _compute_open_day_summary(
                    conn, target_date, include_closed=True
                )
                has_open = (
                    conn.execute(
                        "SELECT COUNT(*) FROM bills WHERE bill_date = ? AND closure_id IS NULL",
                        (target_date,),
                    ).fetchone()[0]
                    > 0
                )
                latest_for_date = conn.execute(
                    "SELECT * FROM daily_closures WHERE close_date = ? ORDER BY id DESC LIMIT 1",
                    (target_date,),
                ).fetchone()

                closure_view = None
                if target_date < get_business_date():
                    summary, by_payment, by_category = full_summary, full_by_payment, full_by_category
                    if not has_open and latest_for_date:
                        closure_view = dict(latest_for_date)

                history = rows_to_dicts(
                    conn.execute("SELECT * FROM daily_closures ORDER BY id DESC LIMIT 30").fetchall()
                )
            return self._send_json(
                {
                    "date": target_date,
                    "summary": summary,
                    "by_payment": by_payment,
                    "by_category": by_category,
                    "full_day": {
                        "summary": full_summary,
                        "by_payment": full_by_payment,
                        "by_category": full_by_category,
                    },
                    "closure": closure_view,
                    "is_locked": bool(active_lock),
                    "lock_unlock_at": active_lock["unlock_at"] if active_lock else None,
                    "history": history,
                }
            )

        if path == "/api/kots":
            today_str = get_business_date()
            with open_conn() as conn:
                if not self._require_auth(conn, roles=VALID_ROLES):
                    return
                kots = rows_to_dicts(
                    conn.execute(
                        "SELECT * FROM kots WHERE kot_date = ? ORDER BY id DESC LIMIT 50",
                        (today_str,),
                    ).fetchall()
                )
            return self._send_json({"kots": kots})

        if path == "/api/backups":
            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}):
                    return
            return self._send_json({"backups": list_backups()})

        if path == "/":
            self.path = "/index.html"
        elif path == "/login":
            self.path = "/login.html"
        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/login":
            csrf_err = self._verify_csrf(require_session_csrf=False)
            if csrf_err:
                return self._send_json({"error": csrf_err}, 403)
            try:
                data = self._read_json()
                username = parse_str(data.get("username"), "username", required=True, max_len=64)
                password = data.get("password")
                if not isinstance(password, str) or not password:
                    raise ValidationError("password is required")
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            with open_conn() as conn:
                user = conn.execute(
                    "SELECT * FROM users WHERE username = ? AND active = 1", (username,)
                ).fetchone()
                if not user:
                    return self._send_json({"error": "Invalid username or password"}, 401)
                ok, needs_upgrade = verify_password(password, user["password_hash"])
                if not ok:
                    return self._send_json({"error": "Invalid username or password"}, 401)

                now = datetime.now()
                now_str = now.strftime("%Y-%m-%d %H:%M:%S")
                expires_str = (now + timedelta(hours=SESSION_MAX_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
                token = secrets.token_hex(24)
                csrf_token = secrets.token_hex(24)
                bdate = get_business_date(now)

                with write_tx(conn):
                    if needs_upgrade:
                        conn.execute(
                            "UPDATE users SET password_hash = ? WHERE id = ?",
                            (hash_password(password), user["id"]),
                        )
                    conn.execute(
                        "DELETE FROM sessions WHERE business_date != ? OR expires_at < ?",
                        (bdate, now_str),
                    )
                    conn.execute(
                        """
                        INSERT INTO sessions (
                            token, username, role, business_date, created_at, last_seen_at, expires_at, csrf_token
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (token, user["username"], user["role"], bdate, now_str, now_str, expires_str, csrf_token),
                    )
            return self._send_json(
                {
                    "token": token,
                    "csrf_token": csrf_token,
                    "username": user["username"],
                    "role": user["role"],
                    "business_date": bdate,
                    "expires_at": expires_str,
                    "must_change_password": bool(user["must_change_password"]),
                }
            )

        if path == "/api/logout":
            with open_conn() as conn:
                session = self._get_session(conn, touch=False)
                csrf_err = self._verify_csrf(session, require_session_csrf=bool(session))
                if csrf_err:
                    return self._send_json({"error": csrf_err}, 403)
                token = self.headers.get("X-Auth-Token", "").strip()
                if token:
                    with write_tx(conn):
                        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            return self._send_json({"ok": True})

        if path == "/api/logout-all":
            try:
                data = self._read_json()
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)
            with open_conn() as conn:
                session = self._require_auth(
                    conn, roles=VALID_ROLES, allow_password_change_pending=True, require_csrf=True
                )
                if not session:
                    return
                target_user = data.get("username")
                revoke_all_users = bool(data.get("all"))
                with write_tx(conn):
                    if revoke_all_users and session["role"] == "admin":
                        cur = conn.execute("DELETE FROM sessions")
                    elif isinstance(target_user, str) and target_user.strip() and session["role"] == "admin":
                        cur = conn.execute("DELETE FROM sessions WHERE username = ?", (target_user.strip(),))
                    else:
                        cur = conn.execute("DELETE FROM sessions WHERE username = ?", (session["username"],))
                    revoked = cur.rowcount
            return self._send_json({"ok": True, "revoked": revoked})

        if path == "/api/change-password":
            try:
                data = self._read_json()
                current_pw = data.get("current_password")
                new_pw = data.get("new_password")
                if not isinstance(current_pw, str) or not current_pw:
                    raise ValidationError("current_password is required")
                validate_password_strength(new_pw, "new_password")
                if current_pw == new_pw:
                    raise ValidationError("new_password must differ from current_password")
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            with open_conn() as conn:
                session = self._require_auth(
                    conn, roles=VALID_ROLES, allow_password_change_pending=True, require_csrf=True
                )
                if not session:
                    return
                user = conn.execute(
                    "SELECT * FROM users WHERE username = ? AND active = 1", (session["username"],)
                ).fetchone()
                if not user:
                    return self._send_json({"error": "User not found"}, 404)
                ok, _ = verify_password(current_pw, user["password_hash"])
                if not ok:
                    return self._send_json({"error": "Current password is incorrect"}, 401)
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                with write_tx(conn):
                    conn.execute(
                        """
                        UPDATE users
                        SET password_hash = ?, must_change_password = 0, password_updated_at = ?
                        WHERE id = ?
                        """,
                        (hash_password(new_pw), now_str, user["id"]),
                    )
                    conn.execute(
                        "DELETE FROM sessions WHERE username = ? AND token != ?",
                        (session["username"], session["token"]),
                    )
            return self._send_json({"ok": True})

        if path == "/api/users":
            try:
                data = self._read_json()
                username = parse_str(data.get("username"), "username", required=True, max_len=64)
                password = validate_password_strength(data.get("password"), "password")
                role = parse_str(data.get("role", "cashier"), "role", required=True, max_len=20).lower()
                if role not in VALID_ROLES:
                    raise ValidationError(f"role must be one of {sorted(VALID_ROLES)}")
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}, require_csrf=True):
                    return
                try:
                    with write_tx(conn):
                        conn.execute(
                            """
                            INSERT INTO users (username, password_hash, role, must_change_password, password_updated_at)
                            VALUES (?, ?, ?, 0, ?)
                            """,
                            (username, hash_password(password), role, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                        )
                except sqlite3.IntegrityError:
                    return self._send_json({"error": "Username already exists"}, 400)
            return self._send_json({"ok": True}, 201)

        if path == "/api/bills":
            try:
                data = self._read_json()
                lines = data.get("items")
                if not isinstance(lines, list) or not lines:
                    raise ValidationError("Bill must have at least one item")
                if len(lines) > 200:
                    raise ValidationError("Too many line items in a single bill")
                discount_pct = parse_decimal(
                    data.get("discount_pct", 0),
                    "discount_pct",
                    min_val=Decimal("0"),
                    max_val=Decimal("100"),
                    default=Decimal("0"),
                )
                order_type = parse_str(data.get("order_type", "Dine-In"), "order_type", required=True, max_len=32)
                if order_type not in VALID_ORDER_TYPES:
                    raise ValidationError(f"order_type must be one of {sorted(VALID_ORDER_TYPES)}")
                table_no = parse_str(data.get("table_no", ""), "table_no", max_len=32)
                waiter_name = parse_str(data.get("waiter_name", ""), "waiter_name", max_len=64)
                payment_mode = parse_str(data.get("payment_mode", "Cash"), "payment_mode", required=True, max_len=32)
                narration = parse_str(data.get("narration", ""), "narration", max_len=200)

                parsed_lines = []
                for idx, line in enumerate(lines):
                    if not isinstance(line, dict):
                        raise ValidationError(f"items[{idx}] must be an object")
                    item_id = parse_int(line.get("item_id"), f"items[{idx}].item_id", min_val=1)
                    qty = parse_int(line.get("qty"), f"items[{idx}].qty", min_val=1, max_val=10000)
                    parsed_lines.append((item_id, qty))
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            now = datetime.now()
            bill_date = get_business_date(now)
            bill_time = now.strftime("%H:%M:%S")

            with open_conn() as conn:
                if not self._require_auth(conn, roles=VALID_ROLES, require_csrf=True):
                    return
                with write_tx(conn):
                    lock_row = get_active_lock(conn)
                    if lock_row:
                        return self._send_json(
                            {"error": f"Daily sales closed. Billing locked until {lock_row['unlock_at']}."},
                            403,
                        )
                    pm_row = conn.execute(
                        "SELECT name FROM payment_modes WHERE name = ? AND active = 1",
                        (payment_mode,),
                    ).fetchone()
                    if not pm_row:
                        return self._send_json({"error": f"Invalid or inactive payment mode: {payment_mode}"}, 400)

                    resolved_lines = []
                    for item_id, qty in parsed_lines:
                        row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
                        if not row:
                            return self._send_json({"error": f"Unknown item_id: {item_id}"}, 400)
                        if row["is_blocked"]:
                            return self._send_json({"error": f"Item '{row['name']}' is blocked"}, 400)
                        rate_dec = parse_decimal(row["price"], "item.price", min_val=Decimal("0"))
                        tax_dec = parse_decimal(row["tax_rate"], "item.tax_rate", min_val=Decimal("0"))
                        resolved_lines.append(
                            {
                                "item_id": row["id"],
                                "code": row["code"],
                                "name": row["name"],
                                "qty": qty,
                                "rate": rate_dec,
                                "tax_rate": tax_dec,
                            }
                        )

                    totals = calculate_bill_totals(resolved_lines, discount_pct)
                    next_bill_no = (
                        conn.execute(
                            "SELECT COALESCE(MAX(bill_no), 0) FROM bills WHERE bill_date = ? AND closure_id IS NULL",
                            (bill_date,),
                        ).fetchone()[0]
                        or 0
                    ) + 1

                    cur = conn.execute(
                        """
                        INSERT INTO bills (
                            bill_no, bill_date, bill_time, order_type, table_no, waiter_name,
                            payment_mode, subtotal, discount_pct, discount_amt, tax_amt,
                            round_off, total_amt, status, narration
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PAID', ?)
                        """,
                        (
                            next_bill_no,
                            bill_date,
                            bill_time,
                            order_type,
                            table_no,
                            waiter_name,
                            payment_mode,
                            float(totals["subtotal"]),
                            float(totals["discount_pct"]),
                            float(totals["discount_amt"]),
                            float(totals["tax_amt"]),
                            float(totals["round_off"]),
                            float(totals["total_amt"]),
                            narration,
                        ),
                    )
                    bill_id = cur.lastrowid

                    for cl in totals["lines"]:
                        conn.execute(
                            """
                            INSERT INTO bill_items (
                                bill_id, item_id, item_code, item_name, qty, rate, tax_rate, tax_amt, line_total
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                bill_id,
                                cl["item_id"],
                                cl["code"],
                                cl["name"],
                                cl["qty"],
                                float(cl["rate"]),
                                float(cl["tax_rate"]),
                                float(cl["tax_amt"]),
                                float(cl["line_total"]),
                            ),
                        )

                    bill = dict(conn.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone())
                    items = rows_to_dicts(
                        conn.execute("SELECT * FROM bill_items WHERE bill_id = ?", (bill_id,)).fetchall()
                    )
            return self._send_json({"bill": bill, "items": items}, 201)

        if path == "/api/print/raw":
            try:
                data = self._read_json()
                text = data.get("text")
                if not isinstance(text, str) or not text.strip():
                    raise ValidationError("Receipt text is required")
                override_printer = parse_str(data.get("printer_name", ""), "printer_name", max_len=160)
                include_qr = bool(data.get("include_qr", False))
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            with open_conn() as conn:
                if not self._require_auth(conn, roles=VALID_ROLES, require_csrf=True):
                    return
                row = conn.execute(
                    """
                    SELECT thermal_printer, print_paper_width, print_font_size, print_feed_lines,
                           print_bold, highlight_total, show_qr_on_bill, payment_qr
                    FROM company_profile WHERE id = 1
                    """
                ).fetchone()
                configured = override_printer or (row["thermal_printer"] if row else "")
                if configured == "__BROWSER__":
                    return self._send_json({"error": "Browser print mode is selected"}, 400)
                printer_name = configured or auto_select_thermal_printer()
                paper_width = (row["print_paper_width"] if row and row["print_paper_width"] else "80mm")
                font_size = int(row["print_font_size"]) if row and row["print_font_size"] is not None else 11
                feed_lines = int(row["print_feed_lines"]) if row and row["print_feed_lines"] is not None else 3
                bold = bool(row["print_bold"]) if row else False
                highlight_total = bool(row["highlight_total"]) if (row and row["highlight_total"] is not None) else True
                allow_qr = True if (not row or row["show_qr_on_bill"] is None) else bool(row["show_qr_on_bill"])
                qr_data_url = (row["payment_qr"] or "") if (include_qr and allow_qr and row) else ""
            if not printer_name:
                return self._send_json({"error": "No physical thermal printer detected"}, 404)
            try:
                raw_print_thermal(
                    printer_name,
                    text,
                    paper_width=paper_width,
                    font_size=font_size,
                    feed_lines=feed_lines,
                    bold=bold,
                    highlight_total=highlight_total,
                    qr_data_url=qr_data_url,
                )
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)
            return self._send_json({"ok": True, "printer": printer_name, "qr_printed": bool(qr_data_url)})

        if path == "/api/kots":
            try:
                data = self._read_json()
                lines = data.get("items")
                if not isinstance(lines, list) or not lines:
                    raise ValidationError("KOT must have at least one item")
                if len(lines) > 200:
                    raise ValidationError("Too many items in KOT")
                order_type = parse_str(data.get("order_type", "Dine-In"), "order_type", required=True, max_len=32)
                if order_type not in VALID_ORDER_TYPES:
                    raise ValidationError(f"order_type must be one of {sorted(VALID_ORDER_TYPES)}")
                table_no = parse_str(data.get("table_no", ""), "table_no", max_len=32)
                waiter_name = parse_str(data.get("waiter_name", ""), "waiter_name", max_len=64)

                parsed_lines = []
                for idx, line in enumerate(lines):
                    if not isinstance(line, dict):
                        raise ValidationError(f"items[{idx}] must be an object")
                    item_id = parse_int(line.get("item_id"), f"items[{idx}].item_id", min_val=1)
                    qty = parse_int(line.get("qty"), f"items[{idx}].qty", min_val=1, max_val=10000)
                    parsed_lines.append((item_id, qty))
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            now = datetime.now()
            kot_date = get_business_date(now)
            kot_time = now.strftime("%H:%M:%S")
            with open_conn() as conn:
                if not self._require_auth(conn, roles=VALID_ROLES, require_csrf=True):
                    return
                with write_tx(conn):
                    lock_row = get_active_lock(conn)
                    if lock_row:
                        return self._send_json(
                            {"error": f"Daily sales closed. KOT locked until {lock_row['unlock_at']}."},
                            403,
                        )
                    resolved_lines = []
                    for item_id, qty in parsed_lines:
                        row = conn.execute("SELECT id, code, name, is_blocked FROM items WHERE id = ?", (item_id,)).fetchone()
                        if not row:
                            return self._send_json({"error": f"Unknown item_id: {item_id}"}, 400)
                        if row["is_blocked"]:
                            return self._send_json({"error": f"Item '{row['name']}' is blocked"}, 400)
                        resolved_lines.append(
                            {
                                "item_id": row["id"],
                                "code": row["code"],
                                "name": row["name"],
                                "qty": qty,
                            }
                        )
                    next_kot = (
                        conn.execute(
                            "SELECT COALESCE(MAX(kot_no), 0) FROM kots WHERE kot_date = ?", (kot_date,)
                        ).fetchone()[0]
                        or 0
                    ) + 1
                    cur = conn.execute(
                        """
                        INSERT INTO kots (kot_no, kot_date, kot_time, table_no, waiter_name, order_type, items_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            next_kot,
                            kot_date,
                            kot_time,
                            table_no,
                            waiter_name,
                            order_type,
                            json.dumps(resolved_lines),
                        ),
                    )
                    kot = dict(conn.execute("SELECT * FROM kots WHERE id = ?", (cur.lastrowid,)).fetchone())
            return self._send_json({"kot": kot}, 201)

        if path == "/api/daily-close":
            now = datetime.now()
            try:
                data = self._read_json()
                raw_date = data.get("date")
                target_date = parse_date_str(raw_date, "date") if raw_date else get_business_date(now)
                notes = parse_str(data.get("notes", ""), "notes", max_len=500)
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            closed_at = now.strftime("%Y-%m-%d %H:%M:%S")
            unlock_at = get_unlock_at(now)
            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}, require_csrf=True):
                    return
                with write_tx(conn):
                    summary, by_payment, by_category = _compute_open_day_summary(conn, target_date)

                    c_cur = conn.execute(
                        """
                        INSERT INTO daily_closures (
                            close_date, closed_at, unlock_at, paid_bills, refund_bills,
                            gross_sales, refund_amt, net_sales, payment_json, category_json, notes
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            target_date,
                            closed_at,
                            unlock_at,
                            summary["paid_bills"],
                            summary["refund_bills"],
                            summary["gross_sales"],
                            summary["refund_amt"],
                            summary["net_sales"],
                            json.dumps(by_payment),
                            json.dumps(by_category),
                            notes,
                        ),
                    )
                    closure_id = c_cur.lastrowid
                    conn.execute(
                        "UPDATE bills SET closure_id = ? WHERE bill_date = ? AND closure_id IS NULL",
                        (closure_id, target_date),
                    )
                    closure = dict(
                        conn.execute("SELECT * FROM daily_closures WHERE id = ?", (closure_id,)).fetchone()
                    )
            backup_database(f"daily_close_{target_date}")
            return self._send_json({"closure": closure}, 201)

        if path == "/api/backups":
            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}, require_csrf=True):
                    return
            backup_path = backup_database("manual")
            return self._send_json(
                {
                    "ok": True,
                    "backup": backup_path.name if backup_path else None,
                    "backups": list_backups(),
                },
                201,
            )

        if path == "/api/items":
            try:
                data = self._read_json()
                code = parse_str(data.get("code"), "code", required=True, max_len=32)
                name = parse_str(data.get("name"), "name", required=True, max_len=120)
                raw_grp = data.get("group_id")
                group_id = parse_int(raw_grp, "group_id", min_val=1) if raw_grp not in (None, "") else None
                price = money_round(
                    parse_decimal(data.get("price", 0), "price", min_val=Decimal("0"), max_val=Decimal("1000000"))
                )
                tax_rate = money_round(
                    parse_decimal(
                        data.get("tax_rate", 0), "tax_rate", min_val=Decimal("0"), max_val=Decimal("100"), default=Decimal("0")
                    )
                )
                is_blocked = 1 if data.get("is_blocked") else 0
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}, require_csrf=True):
                    return
                try:
                    with write_tx(conn):
                        cur = conn.execute(
                            "INSERT INTO items (code, name, group_id, price, tax_rate, is_blocked) VALUES (?, ?, ?, ?, ?, ?)",
                            (code, name, group_id, float(price), float(tax_rate), is_blocked),
                        )
                        item = dict(conn.execute("SELECT * FROM items WHERE id = ?", (cur.lastrowid,)).fetchone())
                    return self._send_json({"item": item}, 201)
                except sqlite3.IntegrityError as e:
                    return self._send_json({"error": str(e)}, 400)

        if path == "/api/items/import":
            try:
                data = self._read_json()
                raw_text = data.get("text")
                if not isinstance(raw_text, str) or not raw_text.strip():
                    raise ValidationError("text file content is required")
                if len(raw_text) > 512_000:
                    raise ValidationError("text file is too large (max 500 KB)")
                raw_def_grp = data.get("default_group_id")
                default_group_id = (
                    parse_int(raw_def_grp, "default_group_id", min_val=1)
                    if raw_def_grp not in (None, "")
                    else None
                )
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}, require_csrf=True):
                    return
                try:
                    result = _import_items_from_text(conn, raw_text, default_group_id)
                    return self._send_json(result, 200)
                except sqlite3.IntegrityError as e:
                    return self._send_json({"error": str(e)}, 400)

        if path == "/api/groups":
            try:
                data = self._read_json()
                name = parse_str(data.get("name"), "name", required=True, max_len=80)
                sort_order = parse_int(data.get("sort_order", 0), "sort_order", min_val=0, max_val=9999, default=0)
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}, require_csrf=True):
                    return
                try:
                    with write_tx(conn):
                        cur = conn.execute(
                            "INSERT INTO item_groups (name, sort_order) VALUES (?, ?)",
                            (name, sort_order),
                        )
                    return self._send_json({"id": cur.lastrowid}, 201)
                except sqlite3.IntegrityError as e:
                    return self._send_json({"error": str(e)}, 400)

        if path == "/api/waiters":
            try:
                data = self._read_json()
                code = parse_str(data.get("code"), "code", required=True, max_len=16)
                name = parse_str(data.get("name"), "name", required=True, max_len=64)
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}, require_csrf=True):
                    return
                try:
                    with write_tx(conn):
                        cur = conn.execute(
                            "INSERT INTO waiters (code, name) VALUES (?, ?)",
                            (code, name),
                        )
                    return self._send_json({"id": cur.lastrowid}, 201)
                except sqlite3.IntegrityError as e:
                    return self._send_json({"error": str(e)}, 400)

        if path == "/api/tables":
            try:
                data = self._read_json()
                table_no = parse_str(data.get("table_no"), "table_no", required=True, max_len=24)
                section = parse_str(data.get("section", "Main Hall"), "section", max_len=64, default="Main Hall")
                seats = parse_int(data.get("seats", 4), "seats", min_val=1, max_val=100, default=4)
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}, require_csrf=True):
                    return
                try:
                    with write_tx(conn):
                        cur = conn.execute(
                            "INSERT INTO tables_master (table_no, section, seats) VALUES (?, ?, ?)",
                            (table_no, section, seats),
                        )
                    return self._send_json({"id": cur.lastrowid}, 201)
                except sqlite3.IntegrityError as e:
                    return self._send_json({"error": str(e)}, 400)

        return self._send_json({"error": "Not found"}, 404)

    def do_PUT(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/company":
            try:
                data = self._read_json()
                name = parse_str(data.get("name", "Udupi Gardenia"), "name", required=True, max_len=120)
                tagline = parse_str(data.get("tagline", ""), "tagline", max_len=200)
                address = parse_str(data.get("address", ""), "address", max_len=240)
                phone = parse_str(data.get("phone", ""), "phone", max_len=40)
                gstin = parse_str(data.get("gstin", ""), "gstin", max_len=32)
                receipt_footer = parse_str(data.get("receipt_footer", ""), "receipt_footer", max_len=200)
                thermal_printer = parse_str(data.get("thermal_printer", ""), "thermal_printer", max_len=160)
                print_paper_width = parse_str(
                    data.get("print_paper_width", "80mm") or "80mm", "print_paper_width", max_len=16
                )
                if print_paper_width not in ("80mm", "58mm"):
                    raise ValidationError("print_paper_width must be 80mm or 58mm")
                print_font_family = parse_str(
                    data.get("print_font_family", "Consolas") or "Consolas", "print_font_family", max_len=40
                )
                if print_font_family not in ("Consolas", "Courier New", "Lucida Console", "monospace", "Segoe UI", "Arial"):
                    raise ValidationError("Invalid print_font_family")
                print_font_size = parse_int(
                    data.get("print_font_size", 11), "print_font_size", min_val=8, max_val=18, default=11
                )
                print_line_height = float(
                    parse_decimal(
                        data.get("print_line_height", "1.2"),
                        "print_line_height",
                        min_val=Decimal("1.0"),
                        max_val=Decimal("2.0"),
                        default=Decimal("1.2"),
                    )
                )
                print_margin_x = parse_int(
                    data.get("print_margin_x", 2), "print_margin_x", min_val=0, max_val=10, default=2
                )
                print_margin_top = parse_int(
                    data.get("print_margin_top", 1), "print_margin_top", min_val=0, max_val=15, default=1
                )
                print_feed_lines = parse_int(
                    data.get("print_feed_lines", 3), "print_feed_lines", min_val=0, max_val=10, default=3
                )
                bill_columns = parse_int(
                    data.get("bill_columns", 40), "bill_columns", min_val=30, max_val=50, default=40
                )
                bill_divider_char = parse_str(
                    data.get("bill_divider_char", "-") or "-", "bill_divider_char", max_len=2
                )
                if bill_divider_char not in ("-", "=", "*", "."):
                    raise ValidationError("bill_divider_char must be one of -, =, *, .")
                bill_title = parse_str(data.get("bill_title", ""), "bill_title", max_len=48)
                print_bold = 1 if data.get("print_bold") else 0
                show_tagline = 1 if data.get("show_tagline", 1) else 0
                show_address = 1 if data.get("show_address", 1) else 0
                show_phone = 1 if data.get("show_phone", 1) else 0
                show_gstin = 1 if data.get("show_gstin", 1) else 0
                show_table_waiter = 1 if data.get("show_table_waiter", 1) else 0
                show_round_off = 1 if data.get("show_round_off", 1) else 0
                show_qr_on_bill = 1 if data.get("show_qr_on_bill", 1) else 0
                highlight_total = 1 if data.get("highlight_total", 1) else 0
                payment_qr = data.get("payment_qr", "") or ""
                if not isinstance(payment_qr, str):
                    raise ValidationError("Invalid QR image format")
                if payment_qr and not payment_qr.startswith("data:image/"):
                    raise ValidationError("Invalid QR image format")
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}, require_csrf=True):
                    return
                with write_tx(conn):
                    conn.execute(
                        """
                        UPDATE company_profile
                        SET name = ?, tagline = ?, address = ?, phone = ?, gstin = ?, receipt_footer = ?,
                            payment_qr = ?, thermal_printer = ?, print_paper_width = ?,
                            print_font_family = ?, print_font_size = ?, print_line_height = ?,
                            print_margin_x = ?, print_margin_top = ?, print_feed_lines = ?,
                            bill_columns = ?, bill_divider_char = ?, bill_title = ?, print_bold = ?,
                            show_tagline = ?, show_address = ?, show_phone = ?, show_gstin = ?,
                            show_table_waiter = ?, show_round_off = ?, show_qr_on_bill = ?, highlight_total = ?
                        WHERE id = 1
                        """,
                        (
                            name, tagline, address, phone, gstin, receipt_footer,
                            payment_qr, thermal_printer, print_paper_width,
                            print_font_family, print_font_size, print_line_height,
                            print_margin_x, print_margin_top, print_feed_lines,
                            bill_columns, bill_divider_char, bill_title, print_bold,
                            show_tagline, show_address, show_phone, show_gstin,
                            show_table_waiter, show_round_off, show_qr_on_bill, highlight_total,
                        ),
                    )
            return self._send_json({"ok": True})

        if path.startswith("/api/items/"):
            item_id = path.split("/")[-1]
            if not item_id.isdigit():
                return self._send_json({"error": "Invalid item id"}, 400)
            try:
                data = self._read_json()
                code = parse_str(data.get("code"), "code", required=True, max_len=32)
                name = parse_str(data.get("name"), "name", required=True, max_len=120)
                raw_grp = data.get("group_id")
                group_id = parse_int(raw_grp, "group_id", min_val=1) if raw_grp not in (None, "") else None
                price = money_round(
                    parse_decimal(data.get("price", 0), "price", min_val=Decimal("0"), max_val=Decimal("1000000"))
                )
                tax_rate = money_round(
                    parse_decimal(
                        data.get("tax_rate", 0), "tax_rate", min_val=Decimal("0"), max_val=Decimal("100"), default=Decimal("0")
                    )
                )
                is_blocked = 1 if data.get("is_blocked") else 0
            except ValidationError as e:
                return self._send_json({"error": str(e)}, 400)

            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}, require_csrf=True):
                    return
                try:
                    with write_tx(conn):
                        cur = conn.execute(
                            """
                            UPDATE items
                            SET code = ?, name = ?, group_id = ?, price = ?, tax_rate = ?, is_blocked = ?
                            WHERE id = ?
                            """,
                            (code, name, group_id, float(price), float(tax_rate), is_blocked, int(item_id)),
                        )
                        if cur.rowcount == 0:
                            return self._send_json({"error": "Item not found"}, 404)
                except sqlite3.IntegrityError as e:
                    return self._send_json({"error": str(e)}, 400)
            return self._send_json({"ok": True})

        return self._send_json({"error": "Not found"}, 404)

    def do_PATCH(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/items/") and path.endswith("/toggle-block"):
            parts = path.strip("/").split("/")
            if len(parts) != 4 or not parts[2].isdigit():
                return self._send_json({"error": "Invalid item id"}, 400)
            item_id = int(parts[2])
            with open_conn() as conn:
                if not self._require_auth(conn, roles={"admin"}, require_csrf=True):
                    return
                with write_tx(conn):
                    cur = conn.execute(
                        "UPDATE items SET is_blocked = 1 - is_blocked WHERE id = ?", (item_id,)
                    )
                    if cur.rowcount == 0:
                        return self._send_json({"error": "Item not found"}, 404)
            return self._send_json({"ok": True})

        if path.startswith("/api/users/") and path.endswith("/toggle-active"):
            parts = path.strip("/").split("/")
            if len(parts) != 4 or not parts[2].isdigit():
                return self._send_json({"error": "Invalid user id"}, 400)
            user_id = int(parts[2])
            with open_conn() as conn:
                session = self._require_auth(conn, roles={"admin"}, require_csrf=True)
                if not session:
                    return
                target = conn.execute("SELECT id, username, active FROM users WHERE id = ?", (user_id,)).fetchone()
                if not target:
                    return self._send_json({"error": "User not found"}, 404)
                if target["username"] == session["username"]:
                    return self._send_json({"error": "Cannot deactivate your own active account"}, 400)
                new_active = 1 - target["active"]
                with write_tx(conn):
                    conn.execute("UPDATE users SET active = ? WHERE id = ?", (new_active, user_id))
                    if new_active == 0:
                        conn.execute("DELETE FROM sessions WHERE username = ?", (target["username"],))
            return self._send_json({"ok": True, "active": bool(new_active)})

        return self._send_json({"error": "Not found"}, 404)


def find_app_browser() -> str | None:
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        os.path.join(local_app, r"Microsoft\Edge\Application\msedge.exe") if local_app else "",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.join(local_app, r"Google\Chrome\Application\chrome.exe") if local_app else "",
        shutil.which("msedge"),
        shutil.which("chrome"),
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


def main():
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), POSHandler)
    url = f"http://127.0.0.1:{PORT}/login.html"
    print(f"Udupi Gardenia POS running at {url}")

    if os.environ.get("UDUPI_NO_BROWSER") != "1":
        browser = find_app_browser()
        if browser:
            profile_dir = APP_DIR / ".app_profile"
            subprocess.Popen(
                [
                    browser,
                    f"--app={url}",
                    "--start-maximized",
                    "--kiosk-printing",
                    f"--user-data-dir={profile_dir}",
                ]
            )
        else:
            webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
