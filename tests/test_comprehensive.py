import base64
from contextlib import closing
from datetime import datetime, timedelta
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server as pos_server


class POSComprehensiveTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.orig_db = pos_server.DB_PATH
        self.orig_backup = pos_server.BACKUP_DIR
        self.orig_env_pw = os.environ.get("UDUPI_ADMIN_PASSWORD")
        self.orig_force = os.environ.get("UDUPI_FORCE_PASSWORD_CHANGE")

        pos_server.DB_PATH = self.tmp_path / "comp_test.db"
        pos_server.BACKUP_DIR = self.tmp_path / "backups"
        os.environ["UDUPI_ADMIN_PASSWORD"] = "9380032359"
        os.environ["UDUPI_FORCE_PASSWORD_CHANGE"] = "0"

        pos_server.init_db()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), pos_server.POSHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

        pos_server.DB_PATH = self.orig_db
        pos_server.BACKUP_DIR = self.orig_backup
        if self.orig_env_pw is None:
            os.environ.pop("UDUPI_ADMIN_PASSWORD", None)
        else:
            os.environ["UDUPI_ADMIN_PASSWORD"] = self.orig_env_pw
        if self.orig_force is None:
            os.environ.pop("UDUPI_FORCE_PASSWORD_CHANGE", None)
        else:
            os.environ["UDUPI_FORCE_PASSWORD_CHANGE"] = self.orig_force
        self.tmpdir.cleanup()

    def request(self, method: str, path: str, body=None, *, token: str = "", csrf_token: str = ""):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Origin": f"http://127.0.0.1:{self.port}"}
        raw_body = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(body).encode("utf-8")
        if token:
            headers["X-Auth-Token"] = token
        if csrf_token:
            headers["X-CSRF-Token"] = csrf_token
        try:
            conn.request(method, path, body=raw_body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = raw
            return resp.status, parsed
        finally:
            conn.close()

    def login(self, username: str, password: str) -> dict:
        status, data = self.request("POST", "/api/login", {"username": username, "password": password})
        self.assertEqual(status, 200, f"Login failed: {data}")
        return data

    def test_default_menu_seed_and_updated_prices(self):
        admin = self.login("admin", "9380032359")
        st, boot = self.request("GET", "/api/bootstrap", token=admin["token"])
        self.assertEqual(st, 200)
        self.assertEqual(len(boot["groups"]), 27)
        self.assertEqual(len(boot["items"]), 407)
        by_code = {it["code"]: it for it in boot["items"]}
        self.assertEqual(by_code["2"]["price"], 40.0)
        self.assertEqual(by_code["5"]["price"], 60.0)
        self.assertEqual(by_code["1020"]["price"], 30.0)
        self.assertEqual(by_code["01"]["price"], 30.0)

    def test_two_character_password_supported_and_one_char_rejected(self):
        admin = self.login("admin", "9380032359")
        st_bad, _ = self.request(
            "POST",
            "/api/users",
            {"username": "c_short", "password": "1", "role": "cashier"},
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        self.assertEqual(st_bad, 400)

        st_ok, _ = self.request(
            "POST",
            "/api/users",
            {"username": "c_two", "password": "12", "role": "cashier"},
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        self.assertEqual(st_ok, 201)
        cashier = self.login("c_two", "12")
        self.assertEqual(cashier["role"], "cashier")

    def test_txt_menu_import_formats_and_upsert(self):
        admin = self.login("admin", "9380032359")
        txt_payload = (
            "## CUSTOM DRINKS\n"
            "- Mint Mojito: 110\n"
            "bad line without separator\n"
            "2, Coffee, 45, hot Bevarages\n"
            "99901, Special Poha, 75, Breakfast\n"
        )
        st, res = self.request(
            "POST",
            "/api/items/import",
            {"text": txt_payload},
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        self.assertEqual(st, 200, res)
        self.assertEqual(res["inserted"], 2)
        self.assertEqual(res["updated"], 1)
        self.assertEqual(len(res["errors"]), 1)

        _, boot = self.request("GET", "/api/bootstrap", token=admin["token"])
        by_code = {it["code"]: it for it in boot["items"]}
        self.assertEqual(by_code["2"]["price"], 45.0)
        self.assertEqual(by_code["99901"]["name"], "Special Poha")
        self.assertEqual(by_code["99901"]["price"], 75.0)

    def test_print_settings_validation_and_escpos_payload(self):
        admin = self.login("admin", "9380032359")

        # Invalid paper width rejected
        st_bad, _ = self.request(
            "PUT",
            "/api/company",
            {"name": "Udupi Gardenia", "print_paper_width": "A4"},
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        self.assertEqual(st_bad, 400)

        # Valid 58mm print + full bill customization settings saved
        st_ok, _ = self.request(
            "PUT",
            "/api/company",
            {
                "name": "Udupi Gardenia",
                "thermal_printer": "POS-58-Test",
                "print_paper_width": "58mm",
                "print_font_family": "Courier New",
                "print_font_size": 10,
                "print_line_height": 1.4,
                "print_margin_x": 3,
                "print_margin_top": 2,
                "print_feed_lines": 2,
                "bill_columns": 32,
                "bill_divider_char": "*",
                "bill_title": "CASH BILL",
                "print_bold": 1,
                "show_tagline": 0,
                "show_phone": 1,
                "show_round_off": 0,
                "show_qr_on_bill": 0,
                "highlight_total": 1,
            },
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        self.assertEqual(st_ok, 200)

        _, boot_after = self.request("GET", "/api/bootstrap", token=admin["token"])
        self.assertEqual(boot_after["company"]["print_font_family"], "Courier New")
        self.assertEqual(boot_after["company"]["bill_columns"], 32)
        self.assertEqual(boot_after["company"]["bill_divider_char"], "*")
        self.assertEqual(boot_after["company"]["bill_title"], "CASH BILL")
        self.assertEqual(boot_after["company"]["show_tagline"], 0)
        self.assertEqual(boot_after["company"]["show_qr_on_bill"], 0)
        self.assertEqual(boot_after["company"]["highlight_total"], 1)

        # Invalid font family rejected
        st_bad_font, _ = self.request(
            "PUT",
            "/api/company",
            {"name": "Udupi Gardenia", "print_font_family": "Comic Sans MS"},
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        self.assertEqual(st_bad_font, 400)

        # Verify raw_print_thermal receives expected settings and generates ESC/POS auto-cut
        captured = {}

        def fake_raw(
            printer_name,
            text,
            *,
            paper_width="80mm",
            font_size=11,
            feed_lines=3,
            bold=False,
            highlight_total=True,
            qr_data_url="",
        ):
            captured.update(
                {
                    "printer_name": printer_name,
                    "text": text,
                    "paper_width": paper_width,
                    "font_size": font_size,
                    "feed_lines": feed_lines,
                    "bold": bold,
                    "highlight_total": highlight_total,
                    "qr_data_url": qr_data_url,
                }
            )

        from PIL import Image

        qr_img = Image.new("RGBA", (64, 64), (255, 255, 255, 0))
        for px in range(16, 48):
            for py in range(16, 48):
                qr_img.putpixel((px, py), (0, 0, 0, 255))
        buf = io.BytesIO()
        qr_img.save(buf, format="PNG")
        sample_qr = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        with patch.object(pos_server, "raw_print_thermal", side_effect=fake_raw):
            st_p, resp_p = self.request(
                "POST",
                "/api/print/raw",
                {"text": "Bill #1\nNET TOTAL (Cash)       40.00", "include_qr": True},
                token=admin["token"],
                csrf_token=admin["csrf_token"],
            )
            self.assertEqual(st_p, 200, resp_p)
            self.assertEqual(captured["printer_name"], "POS-58-Test")
            self.assertEqual(captured["paper_width"], "58mm")
            self.assertEqual(captured["font_size"], 10)
            self.assertEqual(captured["feed_lines"], 2)
            self.assertTrue(captured["bold"])
            self.assertTrue(captured["highlight_total"])
            self.assertEqual(captured["qr_data_url"], "")
            self.assertFalse(resp_p["qr_printed"])

            # Enable show_qr_on_bill and upload payment QR; include_qr=True must forward it, include_qr=False must omit it
            self.request(
                "PUT",
                "/api/company",
                {
                    "name": "Udupi Gardenia",
                    "thermal_printer": "POS-58-Test",
                    "print_paper_width": "80mm",
                    "show_qr_on_bill": 1,
                    "payment_qr": sample_qr,
                },
                token=admin["token"],
                csrf_token=admin["csrf_token"],
            )
            st_q1, resp_q1 = self.request(
                "POST",
                "/api/print/raw",
                {"text": "Bill #2\nNET TOTAL (UPI)        40.00", "include_qr": True},
                token=admin["token"],
                csrf_token=admin["csrf_token"],
            )
            self.assertEqual(st_q1, 200, resp_q1)
            self.assertTrue(resp_q1["qr_printed"])
            self.assertEqual(captured["qr_data_url"], sample_qr)

            st_q0, resp_q0 = self.request(
                "POST",
                "/api/print/raw",
                {"text": "KOT #1", "include_qr": False},
                token=admin["token"],
                csrf_token=admin["csrf_token"],
            )
            self.assertEqual(st_q0, 200, resp_q0)
            self.assertFalse(resp_q0["qr_printed"])
            self.assertEqual(captured["qr_data_url"], "")

        esc_on = pos_server._build_escpos_payload(
            "Subtotal             40.00\nNET TOTAL (Cash)     40.00\nThank you",
            paper_width="80mm",
            font_size=11,
            feed_lines=2,
            bold=False,
            highlight_total=True,
            qr_data_url=sample_qr,
        )
        self.assertIn(b"\x1bE\x01\x1d!\x01NET TOTAL (Cash)     40.00\n\x1d!\x00\x1bE\x00", esc_on)
        self.assertIn(b"SCAN TO PAY (UPI)", esc_on)
        self.assertIn(b"\x1d\x76\x30\x00\x20\x00", esc_on)  # 80mm -> 256px (32 bytes/row)
        self.assertIn(b"\x1dV\x42\x00", esc_on)

        esc_58 = pos_server._qr_data_url_to_escpos(sample_qr, paper_width="58mm")
        self.assertIn(b"\x1d\x76\x30\x00\x19\x00", esc_58)  # 58mm -> 200px (25 bytes/row)
        self.assertEqual(pos_server._qr_data_url_to_escpos("data:image/png;base64,notvalid!!!"), b"")

        esc_off = pos_server._build_escpos_payload(
            "Subtotal             40.00\nNET TOTAL (Cash)     40.00\nThank you",
            highlight_total=False,
        )
        self.assertNotIn(b"\x1bE\x01\x1d!\x01NET TOTAL", esc_off)

        # Browser-only mode blocks raw print cleanly
        self.request(
            "PUT",
            "/api/company",
            {"name": "Udupi Gardenia", "thermal_printer": "__BROWSER__"},
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        st_b, _ = self.request(
            "POST",
            "/api/print/raw",
            {"text": "Test"},
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        self.assertEqual(st_b, 400)

    def test_past_day_before_yesterday_reports_and_per_day_bill_reset(self):
        admin = self.login("admin", "9380032359")
        _, boot = self.request("GET", "/api/bootstrap", token=admin["token"])
        item = boot["items"][0]

        today = datetime.now().date()
        yesterday = (today - timedelta(days=1)).isoformat()
        day_before = (today - timedelta(days=2)).isoformat()
        today_str = today.isoformat()

        # Insert historical bills for day-before-yesterday (2 shifts) and yesterday
        with pos_server.open_conn() as conn:
            with pos_server.write_tx(conn):
                c1 = conn.execute(
                    "INSERT INTO daily_closures (close_date, closed_at, unlock_at, paid_bills, refund_bills, gross_sales, refund_amt, net_sales) VALUES (?, ?, '', 1, 0, 100.0, 0.0, 100.0)",
                    (day_before, f"{day_before} 14:00:00"),
                ).lastrowid
                b1 = conn.execute(
                    "INSERT INTO bills (bill_no, bill_date, bill_time, order_type, payment_mode, subtotal, total_amt, status, closure_id) VALUES (1, ?, '12:00:00', 'Dine-In', 'Cash', 100.0, 100.0, 'PAID', ?)",
                    (day_before, c1),
                ).lastrowid
                conn.execute(
                    "INSERT INTO bill_items (bill_id, item_id, item_code, item_name, qty, rate, line_total) VALUES (?, ?, ?, ?, 2, 50.0, 100.0)",
                    (b1, item["id"], item["code"], item["name"]),
                )
                # Second bill on day_before (different shift/unclosed)
                b2 = conn.execute(
                    "INSERT INTO bills (bill_no, bill_date, bill_time, order_type, payment_mode, subtotal, total_amt, status, closure_id) VALUES (1, ?, '20:00:00', 'Parcel', 'UPI', 80.0, 80.0, 'PAID', NULL)",
                    (day_before,),
                ).lastrowid
                conn.execute(
                    "INSERT INTO bill_items (bill_id, item_id, item_code, item_name, qty, rate, line_total) VALUES (?, ?, ?, ?, 1, 80.0, 80.0)",
                    (b2, item["id"], item["code"], item["name"]),
                )
                # Yesterday's bill #1
                b3 = conn.execute(
                    "INSERT INTO bills (bill_no, bill_date, bill_time, order_type, payment_mode, subtotal, total_amt, status, closure_id) VALUES (1, ?, '11:00:00', 'Dine-In', 'Cash', 60.0, 60.0, 'PAID', NULL)",
                    (yesterday,),
                ).lastrowid
                conn.execute(
                    "INSERT INTO bill_items (bill_id, item_id, item_code, item_name, qty, rate, line_total) VALUES (?, ?, ?, ?, 1, 60.0, 60.0)",
                    (b3, item["id"], item["code"], item["name"]),
                )

        # Today starts fresh at Bill #1 and 0.00 sales
        _, boot_today = self.request("GET", "/api/bootstrap", token=admin["token"])
        self.assertEqual(boot_today["next_bill_no"], 1)
        self.assertEqual(boot_today["today"]["paid_bills"], 0)
        self.assertEqual(boot_today["today"]["gross_sales"], 0.0)

        # Day-before-yesterday Z-Report returns full_day across all bills on that date (100 + 80 = 180)
        st_dc, dc = self.request("GET", f"/api/daily-close?date={day_before}", token=admin["token"])
        self.assertEqual(st_dc, 200, dc)
        self.assertEqual(dc["summary"]["paid_bills"], 2)
        self.assertEqual(dc["summary"]["net_sales"], 180.0)
        self.assertEqual(dc["full_day"]["summary"]["net_sales"], 180.0)

        # Sales report filtered to day-before-yesterday matches 180.0 only
        st_rep, rep = self.request(
            "GET", f"/api/reports/sales?from={day_before}&to={day_before}", token=admin["token"]
        )
        self.assertEqual(st_rep, 200, rep)
        self.assertEqual(len(rep["daily"]), 1)
        self.assertEqual(rep["daily"][0]["net_sales"], 180.0)

        # Bill #1 for today creates bill_no=1 without colliding with yesterday or day_before
        st_new, new_b = self.request(
            "POST",
            "/api/bills",
            {"order_type": "Dine-In", "payment_mode": "Cash", "items": [{"item_id": item["id"], "qty": 1}]},
            token=admin["token"],
            csrf_token=admin["csrf_token"],
        )
        self.assertEqual(st_new, 201, new_b)
        self.assertEqual(new_b["bill"]["bill_no"], 1)
        self.assertEqual(new_b["bill"]["bill_date"], today_str)

        # Exact bill lookup by ?id= retrieves the right historical bill #1
        st_hist, hist_b = self.request("GET", f"/api/bills/1?id={b2}", token=admin["token"])
        self.assertEqual(st_hist, 200)
        self.assertEqual(hist_b["bill"]["bill_date"], day_before)
        self.assertEqual(hist_b["bill"]["total_amt"], 80.0)

    def test_static_assets_and_path_traversal_blocked(self):
        for route in ("/", "/login.html", "/app.js", "/styles.css"):
            st, _ = self.request("GET", route)
            self.assertEqual(st, 200, f"Expected 200 for {route}")

        # Path traversal attempt should not expose server.py
        st_trav, body_trav = self.request("GET", "/../server.py")
        self.assertNotIn("def hash_password", str(body_trav))
        self.assertIn(st_trav, (200, 403, 404))
        if st_trav == 200:
            # SimpleHTTPRequestHandler normalizes /../server.py to STATIC_DIR/server.py (404)
            self.fail("Unexpected 200 for /../server.py")

    def test_frontend_dom_ids_and_printer_virtual_filter(self):
        html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
        html_ids = set(re.findall(r'id="([^"]+)"', html))
        js_ids = set(re.findall(r'getElementById\("([^"]+)"\)', js))
        self.assertEqual(sorted(js_ids - html_ids), [])

        self.assertTrue(pos_server._is_virtual_printer("Microsoft Print to PDF"))
        self.assertTrue(pos_server._is_virtual_printer("OneNote (Desktop)"))
        self.assertFalse(pos_server._is_virtual_printer("EPSON TM-T82 Receipt"))


if __name__ == "__main__":
    unittest.main()
