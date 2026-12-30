"""End-to-end API tests. Run from the kedai-pos folder: python -m unittest discover -s tests"""
import http.cookiejar
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

TMP = tempfile.TemporaryDirectory()
os.environ["KEDAI_DATA_DIR"] = TMP.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402


class Client:
    def __init__(self, base):
        self.base = base
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=10) as res:
                return res.status, json.loads(res.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.init_db()
        cls.httpd = server.Server(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.owner = Client(base)
        cls.staff = Client(base)
        cls.anon = Client(base)
        status, _ = cls.owner.call("POST", "/api/setup", {"username": "owner", "display_name": "Boss", "password": "password123"})
        assert status == 200
        status, _ = cls.owner.call("POST", "/api/users", {"username": "ali", "display_name": "Ali", "password": "password123"})
        assert status == 201
        status, _ = cls.staff.call("POST", "/api/login", {"username": "ali", "password": "password123"})
        assert status == 200

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def add_product(self, stock=5, price=2.5):
        status, body = self.owner.call("POST", "/api/products", {"name": "Teh", "price": price, "stock": stock})
        self.assertEqual(status, 201)
        return body["id"]

    def stock_of(self, pid):
        _, products = self.owner.call("GET", "/api/products")
        return next(p["stock"] for p in products if p["id"] == pid)

    def sell(self, pid, qty, method="cash", **extra):
        body = {"items": [{"product_id": pid, "quantity": qty}], "payment": {"method": method}, **extra}
        return self.staff.call("POST", "/api/orders", body)

    def order_count(self):
        return len(self.owner.call("GET", "/api/orders")[1])

    def test_cash_is_rounded_to_five_sen_but_qr_is_exact(self):
        pid = self.add_product(stock=20, price=2.37)
        for qty, method, expected in ((1, "cash", 235), (1, "qr", 237), (4, "cash", 950)):
            status, body = self.sell(pid, qty, method)
            self.assertEqual((status, body["total_cents"]), (201, expected))
        self.assertEqual([server.round_cash(c) for c in range(100, 110)],
                         [100, 100, 100, 105, 105, 105, 105, 105, 110, 110])

    def test_refused_sale_leaves_no_open_order(self):
        pid = self.add_product(stock=1)
        before = self.order_count()
        self.assertEqual(self.sell(pid, 2)[0], 409)
        self.assertEqual(self.sell(pid, 1, expected_total_cents=1)[0], 409)
        self.assertEqual(self.sell(pid, 1, "card")[0], 400)
        self.assertEqual(self.order_count(), before)
        self.assertEqual(self.stock_of(pid), 1)

    def test_retried_sale_is_recorded_once(self):
        pid = self.add_product(stock=5)
        first = self.sell(pid, 1, client_ref="retry-1")[1]
        second = self.sell(pid, 1, client_ref="retry-1")[1]
        self.assertEqual(first["receipt_no"], second["receipt_no"])
        self.assertEqual(self.stock_of(pid), 4)

    def test_open_edit_form_does_not_undo_sales(self):
        pid = self.add_product(stock=50)
        self.sell(pid, 5)
        url = f"/api/products/{pid}"
        self.assertEqual(self.owner.call("PUT", url, {"price": 3, "stock": 50, "stock_base": 50})[0], 200)
        self.assertEqual(self.stock_of(pid), 45)
        self.assertEqual(self.owner.call("PUT", url, {"stock": 60, "stock_base": 50})[0], 409)
        self.assertEqual(self.owner.call("PUT", url, {"stock": 60, "stock_base": 45})[0], 200)
        self.assertEqual(self.stock_of(pid), 60)

    def test_slow_sheet_sync_does_not_block_checkout(self):
        pid = self.add_product(stock=5)
        entered, release = threading.Event(), threading.Event()

        def slow_google(*args, **kwargs):
            entered.set()
            release.wait(15)
            raise RuntimeError("offline")

        self.owner.call("POST", "/api/settings", {"sheet_sync_enabled": True, "google_sheet_id": "x"})
        real = server.sheets_call
        server.sheets_call = slow_google
        worker = threading.Thread(target=lambda: self.owner.call("POST", "/api/google/sync", {}))
        try:
            worker.start()
            self.assertTrue(entered.wait(5))
            self.assertEqual(self.sell(pid, 1)[0], 201)
            self.assertTrue(worker.is_alive())
        finally:
            release.set()
            worker.join(10)
            server.sheets_call = real
            self.owner.call("POST", "/api/settings", {"sheet_sync_enabled": False, "google_sheet_id": ""})

    def test_old_database_is_upgraded(self):
        server.init_db()
        with server.connect() as db:
            db.execute("DROP INDEX idx_orders_client_ref")
            db.execute("ALTER TABLE orders DROP COLUMN client_ref")
            db.execute("ALTER TABLE orders DROP COLUMN rounding_cents")
        server.init_db()
        with server.connect() as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(orders)")}
        self.assertLessEqual({"client_ref", "rounding_cents"}, columns)

    def test_setup_only_once(self):
        status, _ = self.anon.call("POST", "/api/setup", {"username": "other", "password": "password123"})
        self.assertEqual(status, 409)

    def test_requires_login(self):
        self.assertEqual(self.anon.call("GET", "/api/products")[0], 401)

    def test_staff_cannot_use_owner_endpoints(self):
        self.assertEqual(self.staff.call("POST", "/api/products", {"name": "X", "price": 1})[0], 403)
        self.assertEqual(self.staff.call("GET", "/api/expenses")[0], 403)
        self.assertEqual(self.staff.call("GET", "/api/users")[0], 403)
        _, settings = self.staff.call("GET", "/api/settings")
        self.assertNotIn("google_client_id", settings)

    def test_cash_sale_deducts_stock_and_blocks_double_settlement(self):
        pid = self.add_product(stock=5)
        _, order = self.staff.call("POST", "/api/orders", {"items": [{"product_id": pid, "quantity": 2}]})
        status, paid = self.staff.call("POST", f"/api/orders/{order['id']}/pay", {"method": "cash", "cash_received": 10})
        self.assertEqual(status, 200)
        self.assertEqual(paid["change_cents"], 500)
        self.assertEqual(self.stock_of(pid), 3)
        self.assertEqual(self.staff.call("POST", f"/api/orders/{order['id']}/pay", {"method": "qr"})[0], 409)
        self.assertEqual(self.stock_of(pid), 3)

    def test_cash_must_cover_total(self):
        pid = self.add_product()
        _, order = self.staff.call("POST", "/api/orders", {"items": [{"product_id": pid, "quantity": 1}]})
        self.assertEqual(self.staff.call("POST", f"/api/orders/{order['id']}/pay", {"method": "cash", "cash_received": 1})[0], 400)

    def test_split_lines_cannot_oversell(self):
        pid = self.add_product(stock=3)
        items = [{"product_id": pid, "quantity": 2}, {"product_id": pid, "quantity": 2}]
        _, order = self.staff.call("POST", "/api/orders", {"items": items})
        status, body = self.staff.call("POST", f"/api/orders/{order['id']}/pay", {"method": "qr"})
        self.assertEqual(status, 409, body)
        self.assertEqual(self.stock_of(pid), 3)

    def test_refund_restores_stock(self):
        pid = self.add_product(stock=4)
        _, order = self.staff.call("POST", "/api/orders", {"items": [{"product_id": pid, "quantity": 1}]})
        self.staff.call("POST", f"/api/orders/{order['id']}/pay", {"method": "qr"})
        self.assertEqual(self.staff.call("POST", f"/api/orders/{order['id']}/refund", {})[0], 403)
        self.assertEqual(self.owner.call("POST", f"/api/orders/{order['id']}/refund", {"note": "wrong item"})[0], 200)
        self.assertEqual(self.stock_of(pid), 4)

    def test_void_only_open_orders(self):
        pid = self.add_product()
        _, order = self.staff.call("POST", "/api/orders", {"items": [{"product_id": pid, "quantity": 1}]})
        self.assertEqual(self.owner.call("DELETE", f"/api/orders/{order['id']}")[0], 200)
        self.assertEqual(self.owner.call("DELETE", f"/api/orders/{order['id']}")[0], 409)

    def test_bad_ids_return_404(self):
        self.assertEqual(self.owner.call("DELETE", "/api/orders/abc")[0], 404)
        self.assertEqual(self.owner.call("PUT", "/api/products/abc", {"name": "x"})[0], 404)
        self.assertEqual(self.owner.call("POST", "/api/orders/abc/pay", {"method": "cash"})[0], 404)

    def test_duplicate_username_is_friendly(self):
        status, body = self.owner.call("POST", "/api/users", {"username": "ali", "display_name": "Ali 2", "password": "password123"})
        self.assertEqual(status, 409)
        self.assertNotIn("UNIQUE", body["error"])

    def test_login_locks_after_repeated_failures(self):
        self.owner.call("POST", "/api/users", {"username": "kasim", "display_name": "Kasim", "password": "password123"})
        client = Client(self.owner.base)
        try:
            for _ in range(server.LOGIN_MAX_PER_ACCOUNT):
                self.assertEqual(client.call("POST", "/api/login", {"username": "kasim", "password": "wrong-pass"})[0], 401)
            status, body = client.call("POST", "/api/login", {"username": "kasim", "password": "password123"})
            self.assertEqual(status, 429)
            self.assertGreater(body["retry_after"], 0)
            # Another account on the same device is not locked out.
            self.assertEqual(client.call("POST", "/api/login", {"username": "ali", "password": "password123"})[0], 200)
        finally:
            server.LOGIN_FAILURES.clear()

    def test_successful_login_resets_failures(self):
        client = Client(self.owner.base)
        try:
            for _ in range(server.LOGIN_MAX_PER_ACCOUNT - 1):
                client.call("POST", "/api/login", {"username": "ali", "password": "wrong-pass"})
            self.assertEqual(client.call("POST", "/api/login", {"username": "ali", "password": "password123"})[0], 200)
            self.assertEqual(client.call("POST", "/api/login", {"username": "ali", "password": "wrong-pass"})[0], 401)
            self.assertEqual(client.call("POST", "/api/login", {"username": "ali", "password": "password123"})[0], 200)
        finally:
            server.LOGIN_FAILURES.clear()

    def test_tax_applied_to_new_orders(self):
        self.owner.call("POST", "/api/settings", {"tax_enabled": True, "tax_rate": 6})
        try:
            pid = self.add_product(price=10)
            _, order = self.staff.call("POST", "/api/orders", {"items": [{"product_id": pid, "quantity": 1}]})
            _, orders = self.owner.call("GET", "/api/orders")
            saved = next(o for o in orders if o["id"] == order["id"])
            self.assertEqual((saved["subtotal_cents"], saved["tax_cents"], saved["total_cents"]), (1000, 60, 1060))
        finally:
            self.owner.call("POST", "/api/settings", {"tax_enabled": False})


if __name__ == "__main__":
    unittest.main()
