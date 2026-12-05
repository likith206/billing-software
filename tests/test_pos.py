import concurrent.futures
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server as pos_server


class POSRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.orig_db = pos_server.DB_PATH
        self.orig_backup = pos_server.BACKUP_DIR
        self.orig_idle = pos_server.SESSION_IDLE_MINUTES
        self.orig_max_h = pos_server.SESSION_MAX_HOURS
        self.orig_env_pw = os.environ.get("UDUPI_ADMIN_PASSWORD")
        self.orig_force = os.environ.get("UDUPI_FORCE_PASSWORD_CHANGE")

        pos_server.DB_PATH = self.tmp_path / "test_pos.db"
        pos_server.BACKUP_DIR = self.tmp_path / "backups"
        pos_server.SESSION_IDLE_MINUTES = 120
        pos_server.SESSION_MAX_HOURS = 12
        os.environ["UDUPI_ADMIN_PASSWORD"] = "StrongPass!2026"
        os.environ["UDUPI_FORCE_PASSWORD_CHANGE"] = "0"

        pos_server.init_db()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), pos_server.POSHandler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

        pos_server.DB_PATH = self.orig_db
        pos_server.BACKUP_DIR = self.orig_backup
        pos_server.SESSION_IDLE_MINUTES = self.orig_idle
        pos_server.SESSION_MAX_HOURS = self.orig_max_h
        if self.orig_env_pw is None:
            os.environ.pop("UDUPI_ADMIN_PASSWORD", None)
        else:
            os.environ["UDUPI_ADMIN_PASSWORD"] = self.orig_env_pw
        if self.orig_force is None:
            os.environ.pop("UDUPI_FORCE_PASSWORD_CHANGE", None)
        else:
            os.environ["UDUPI_FORCE_PASSWORD_CHANGE"] = self.orig_force
        self.tmpdir.cleanup()

    def request(
        self,
        method: str,
        path: str,
        body: dict | str | None = None,
        *,
        token: str | None = None,
        csrf_token: str | None = None,
        headers: dict[str, str] | None = None,
        content_type: str = "application/json",
    ) -> tuple[int, dict]:
        req_headers = {}
        if content_type is not None:
            req_headers["Content-Type"] = content_type
        if token:
            req_headers["X-Auth-Token"] = token
        if csrf_token:
            req_headers["X-CSRF-Token"] = csrf_token
        if headers:
            req_headers.update(headers)

        data = None
        if body is not None:
            raw = body if isinstance(body, str) else json.dumps(body)
            data = raw.encode("utf-8")

        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=data, headers=req_headers)
            resp = conn.getresponse()
            raw_resp = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw_resp) if raw_resp else {})
        finally:
            conn.close()

    def login(self, username: str, password: str) -> dict:
        status, data = self.request("POST", "/api/login", {"username": username, "password": password})
        self.assertEqual(status, 200, f"Login failed: {data}")
        return data

    def test_random_initial_admin_password_when_env_unset(self):
        custom_db = self.tmp_path / "fresh_random.db"
        pos_server.DB_PATH = custom_db
        os.environ.pop("UDUPI_ADMIN_PASSWORD", None)
        pos_server.init_db()

        with closing(sqlite3.connect(custom_db)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT password_hash, must_change_password FROM users WHERE username = 'admin'").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["must_change_password"], 1)
            ok, _ = pos_server.verify_password("admin123", row["password_hash"])
            self.assertFalse(ok)

    def test_legacy_admin123_user_forced_to_change_password(self):
        with pos_server.open_conn() as conn:
            with pos_server.write_tx(conn):
                conn.execute("DELETE FROM schema_migrations WHERE id = 'm002_flag_legacy_default_pwd'")
                conn.execute(
                    "UPDATE users SET password_hash = ?, must_change_password = 0 WHERE username = 'admin'",
                    (pos_server.hash_password("admin123"),),
                )
        pos_server.init_db()

        sess = self.login("admin", "admin123")
        self.assertTrue(sess["must_change_password"])

        status, body = self.request("GET", "/api/bootstrap", token=sess["token"])
        self.assertEqual(status, 403)
        self.assertTrue(body.get("must_change_password"))

        # Cannot keep admin123
        status, _ = self.request(
            "POST",
            "/api/change-password",
            {"current_password": "admin123", "new_password": "admin123"},
            token=sess["token"],
            csrf_token=sess["csrf_token"],
        )
        self.assertEqual(status, 400)

        # Change to strong password unlocks endpoints
        status, _ = self.request(
            "POST",
            "/api/change-password",
            {"current_password": "admin123", "new_password": "NewStrongPass#99"},
            token=sess["token"],
            csrf_token=sess["csrf_token"],
        )
        self.assertEqual(status, 200)

        status, _ = self.request("GET", "/api/bootstrap", token=sess["token"])
        self.assertEqual(status, 200)

    def test_decimal_billing_precision_and_server_price_enforcement(self):
        # Pure calculation check for Decimal reconciliation
        totals = pos_server.calculate_bill_totals(
            [
                {"item_id": 1, "code": "101", "name": "Item A", "qty": 3, "rate": Decimal("33.33"), "tax_rate": Decimal("0")},
                {"item_id": 2, "code": "102", "name": "Item B", "qty": 1, "rate": Decimal("10.01"), "tax_rate": Decimal("0")},
            ],
            Decimal("15"),
        )
        self.assertEqual(totals["subtotal"], Decimal("110.00"))
        self.assertEqual(totals["discount_amt"], Decimal("16.50"))
        self.assertEqual(sum(l["line_total"] for l in totals["lines"]), Decimal("93.50"))
        self.assertEqual(totals["total_amt"], Decimal("94.00"))
        self.assertEqual(totals["round_off"], Decimal("0.50"))

        # HTTP check: client-supplied rate is ignored; DB rate is used
        sess = self.login("admin", "StrongPass!2026")
        status, boot = self.request("GET", "/api/bootstrap", token=sess["token"])
        self.assertEqual(status, 200)
        first_item = boot["items"][0]

        status, created = self.request(
            "POST",
            "/api/bills",
            {
                "order_type": "Dine-In",
                "payment_mode": "Cash",
                "discount_pct": 10,
                "items": [{"item_id": first_item["id"], "qty": 2, "rate": 0.01}],
            },
            token=sess["token"],
            csrf_token=sess["csrf_token"],
        )
        self.assertEqual(status, 201, created)
        expected_sub = round(first_item["price"] * 2, 2)
        self.assertEqual(created["bill"]["subtotal"], expected_sub)

        # Blocked item cannot be billed
        status, _ = self.request(
            "PATCH",
            f"/api/items/{first_item['id']}/toggle-block",
            {},
            token=sess["token"],
            csrf_token=sess["csrf_token"],
        )
        self.assertEqual(status, 200)
        status, blocked_resp = self.request(
            "POST",
            "/api/bills",
            {"order_type": "Dine-In", "payment_mode": "Cash", "items": [{"item_id": first_item["id"], "qty": 1}]},
            token=sess["token"],
            csrf_token=sess["csrf_token"],
        )
        self.assertEqual(status, 400)
        self.assertIn("blocked", blocked_resp["error"].lower())

    def test_concurrent_bills_and_kots_produce_unique_sequential_numbers(self):
        sess = self.login("admin", "StrongPass!2026")
        _, boot = self.request("GET", "/api/bootstrap", token=sess["token"])
        item_id = boot["items"][0]["id"]

        def create_bill(_):
            return self.request(
                "POST",
                "/api/bills",
                {"order_type": "Dine-In", "payment_mode": "Cash", "items": [{"item_id": item_id, "qty": 1}]},
                token=sess["token"],
                csrf_token=sess["csrf_token"],
            )

        def create_kot(_):
            return self.request(
                "POST",
                "/api/kots",
                {"order_type": "Dine-In", "items": [{"item_id": item_id, "qty": 1}]},
                token=sess["token"],
                csrf_token=sess["csrf_token"],
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            bill_results = list(pool.map(create_bill, range(10)))
            kot_results = list(pool.map(create_kot, range(10)))

        bill_nos = sorted(r[1]["bill"]["bill_no"] for r in bill_results if r[0] == 201)
        kot_nos = sorted(r[1]["kot"]["kot_no"] for r in kot_results if r[0] == 201)
        self.assertEqual(bill_nos, list(range(1, 11)), bill_results)
        self.assertEqual(kot_nos, list(range(1, 11)), kot_results)

    def test_input_validation_rejects_nan_infinity_negatives_and_bools(self):
        sess = self.login("admin", "StrongPass!2026")
        _, boot = self.request("GET", "/api/bootstrap", token=sess["token"])
        item_id = boot["items"][0]["id"]

        bad_item_payloads = [
            {"code": "901", "name": "Bad NaN", "price": "NaN"},
            {"code": "902", "name": "Bad Inf", "price": "Infinity"},
            {"code": "903", "name": "Bad Neg", "price": -5},
            {"code": "904", "name": "Bad Bool", "price": True},
        ]
        for payload in bad_item_payloads:
            status, _ = self.request(
                "POST", "/api/items", payload, token=sess["token"], csrf_token=sess["csrf_token"]
            )
            self.assertEqual(status, 400, f"Expected 400 for {payload}")

        bad_bill_payloads = [
            {"order_type": "Dine-In", "payment_mode": "Cash", "discount_pct": "NaN", "items": [{"item_id": item_id, "qty": 1}]},
            {"order_type": "Dine-In", "payment_mode": "Cash", "discount_pct": 150, "items": [{"item_id": item_id, "qty": 1}]},
            {"order_type": "Dine-In", "payment_mode": "Cash", "items": [{"item_id": item_id, "qty": -2}]},
            {"order_type": "Dine-In", "payment_mode": "Cash", "items": [{"item_id": item_id, "qty": True}]},
            {"order_type": "Dine-In", "payment_mode": "Cash", "items": [{"item_id": item_id, "qty": 1.5}]},
        ]
        for payload in bad_bill_payloads:
            status, _ = self.request(
                "POST", "/api/bills", payload, token=sess["token"], csrf_token=sess["csrf_token"]
            )
            self.assertEqual(status, 400, f"Expected 400 for {payload}")

        # Raw JSON containing NaN token
        status, _ = self.request(
            "POST",
            "/api/items",
            '{"code":"905","name":"RawNaN","price":NaN}',
            token=sess["token"],
            csrf_token=sess["csrf_token"],
        )
        self.assertEqual(status, 400)

    def test_csrf_protection_blocks_missing_token_and_cross_origin(self):
        sess = self.login("admin", "StrongPass!2026")

        # Missing CSRF token
        status, _ = self.request(
            "POST",
            "/api/groups",
            {"name": "Desserts2"},
            token=sess["token"],
        )
        self.assertEqual(status, 403)

        # Cross-origin header
        status, _ = self.request(
            "POST",
            "/api/groups",
            {"name": "Desserts3"},
            token=sess["token"],
            csrf_token=sess["csrf_token"],
            headers={"Origin": "http://evil.local"},
        )
        self.assertEqual(status, 403)

        # Sec-Fetch-Site: cross-site
        status, _ = self.request(
            "POST",
            "/api/groups",
            {"name": "Desserts4"},
            token=sess["token"],
            csrf_token=sess["csrf_token"],
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)

        # Non-JSON Content-Type
        status, _ = self.request(
            "POST",
            "/api/login",
            "username=admin&password=StrongPass!2026",
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(status, 403)

    def test_role_enforcement_separates_cashier_and_admin(self):
        admin = self.login("admin", "StrongPass!2026")
        status, _ = self.request(
            "POST",
            "/api/users",
            {"username": "cashier1", "password": "CashierPass!1", "role": "cashier"},
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        self.assertEqual(status, 201)

        cashier = self.login("cashier1", "CashierPass!1")
        status, boot = self.request("GET", "/api/bootstrap", token=cashier["token"])
        self.assertEqual(status, 200)
        self.assertEqual(boot["users"], [])
        item_id = boot["items"][0]["id"]

        # Cashier can create bill and KOT
        status, _ = self.request(
            "POST",
            "/api/bills",
            {"order_type": "Dine-In", "payment_mode": "Cash", "items": [{"item_id": item_id, "qty": 1}]},
            token=cashier["token"],
            csrf_token=cashier["csrf_token"],
        )
        self.assertEqual(status, 201)

        status, _ = self.request(
            "POST",
            "/api/kots",
            {"order_type": "Dine-In", "items": [{"item_id": item_id, "qty": 1}]},
            token=cashier["token"],
            csrf_token=cashier["csrf_token"],
        )
        self.assertEqual(status, 201)

        # Cashier blocked from admin operations
        admin_endpoints = [
            ("POST", "/api/items", {"code": "999", "name": "Forbidden", "price": 10}),
            ("PUT", f"/api/items/{item_id}", {"code": "101", "name": "Hacked", "price": 1}),
            ("PATCH", f"/api/items/{item_id}/toggle-block", {}),
            ("POST", "/api/groups", {"name": "HackGroup"}),
            ("POST", "/api/waiters", {"code": "W9", "name": "HackWaiter"}),
            ("POST", "/api/tables", {"table_no": "T99"}),
            ("PUT", "/api/company", {"name": "Hacked Hotel"}),
            ("POST", "/api/users", {"username": "rogue", "password": "RoguePass!1", "role": "admin"}),
            ("POST", "/api/daily-close", {"notes": "close"}),
            ("POST", "/api/backups", {}),
            ("GET", "/api/reports/sales", None),
            ("GET", "/api/backups", None),
        ]
        for method, path, payload in admin_endpoints:
            st, _ = self.request(
                method,
                path,
                payload,
                token=cashier["token"],
                csrf_token=cashier["csrf_token"],
            )
            self.assertEqual(st, 403, f"Expected 403 for cashier on {method} {path}, got {st}")

    def test_session_expiry_and_logout_all(self):
        s1 = self.login("admin", "StrongPass!2026")
        s2 = self.login("admin", "StrongPass!2026")

        # Force s1 idle expiry
        past = (datetime.now() - timedelta(minutes=pos_server.SESSION_IDLE_MINUTES + 5)).strftime("%Y-%m-%d %H:%M:%S")
        with pos_server.open_conn() as conn:
            with pos_server.write_tx(conn):
                conn.execute("UPDATE sessions SET last_seen_at = ? WHERE token = ?", (past, s1["token"]))

        st, _ = self.request("GET", "/api/bootstrap", token=s1["token"])
        self.assertEqual(st, 401)

        # s2 still valid, then logout-all revokes s2 and s3
        s3 = self.login("admin", "StrongPass!2026")
        st, _ = self.request(
            "POST", "/api/logout-all", {}, token=s2["token"], csrf_token=s2["csrf_token"]
        )
        self.assertEqual(st, 200)
        st2, _ = self.request("GET", "/api/bootstrap", token=s2["token"])
        st3, _ = self.request("GET", "/api/bootstrap", token=s3["token"])
        self.assertEqual(st2, 401)
        self.assertEqual(st3, 401)

    def test_backup_endpoint_creates_valid_sqlite_backup(self):
        admin = self.login("admin", "StrongPass!2026")
        st, resp = self.request(
            "POST", "/api/backups", {}, token=admin["token"], csrf_token=admin["csrf_token"]
        )
        self.assertEqual(st, 201, resp)
        backup_file = pos_server.BACKUP_DIR / resp["backup"]
        self.assertTrue(backup_file.exists())

        with closing(sqlite3.connect(backup_file)) as bconn:
            cnt = bconn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            self.assertGreater(cnt, 0)

    def test_daily_close_resets_bill_numbers_and_sales_without_locking(self):
        admin = self.login("admin", "StrongPass!2026")
        _, boot = self.request("GET", "/api/bootstrap", token=admin["token"])
        item_id = boot["items"][0]["id"]

        # Create 2 bills in current shift/day
        for expected_no in (1, 2):
            st, b = self.request(
                "POST",
                "/api/bills",
                {"order_type": "Dine-In", "payment_mode": "Cash", "items": [{"item_id": item_id, "qty": 1}]},
                token=admin["token"],
                csrf_token=admin["csrf_token"],
            )
            self.assertEqual(st, 201, b)
            self.assertEqual(b["bill"]["bill_no"], expected_no)

        # Close day -> generates Z-report and resets shift immediately with NO lock
        st, close_resp = self.request(
            "POST",
            "/api/daily-close",
            {"notes": "Shift 1 close"},
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        self.assertEqual(st, 201, close_resp)
        self.assertEqual(close_resp["closure"]["paid_bills"], 2)

        _, boot2 = self.request("GET", "/api/bootstrap", token=admin["token"])
        self.assertFalse(boot2["is_day_closed"])
        self.assertEqual(boot2["next_bill_no"], 1)
        self.assertEqual(boot2["today"]["paid_bills"], 0)
        self.assertEqual(boot2["today"]["gross_sales"], 0.0)

        # Billing continues immediately at #1 and another Z-report close works anytime
        st3, b3 = self.request(
            "POST",
            "/api/bills",
            {"order_type": "Dine-In", "payment_mode": "Cash", "items": [{"item_id": item_id, "qty": 1}]},
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        self.assertEqual(st3, 201, b3)
        self.assertEqual(b3["bill"]["bill_no"], 1)

        st4, close2 = self.request(
            "POST",
            "/api/daily-close",
            {"notes": "Shift 2 close"},
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        self.assertEqual(st4, 201, close2)
        self.assertEqual(close2["closure"]["paid_bills"], 1)

        # Full-day report includes all bills across shifts on that date anytime
        st5, dc = self.request("GET", "/api/daily-close", token=admin["token"])
        self.assertEqual(st5, 200, dc)
        self.assertEqual(dc["full_day"]["summary"]["paid_bills"], 3)


if __name__ == "__main__":
    unittest.main()
