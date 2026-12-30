"""Offline checkout safety tests: no PayPal or SMTP requests."""
import hashlib
import json
import os
import pathlib
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = ROOT.name
import server

class CheckoutTest(unittest.TestCase):
    def setUp(self):
        server.DB = pathlib.Path(ROOT.name) / ("test-" + str(time.time_ns()) + ".sqlite3")
        server.init_db()
        self.env = patch.dict(os.environ, {
            "PAYPAL_CLIENT_ID": "testing-id",
            "PAYPAL_CLIENT_SECRET": "testing-secret",
            "PAYPAL_MERCHANT_ID": "testing-merchant",
            "DELIVERY_SECRET_KEY": "offline-fixture-not-a-real-secret-12345",
            "SMTP_HOST": "smtp.gmail.com",
            "SMTP_USER": "test@example.com",
            "SMTP_PASSWORD": "testing-password",
            "MAIL_FROM": "test@example.com",
            "CHECKOUT_LIVE": "true",
        }, clear=False)
        self.env.start()
        self.base = patch.object(server, "BASE_URL", "https://example.invalid")
        self.base.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.base.stop)

    def add_asset(self, sku, filename):
        folder = server.GUIDES / sku
        folder.mkdir(parents=True, exist_ok=True)
        stored = str(time.time_ns())
        (folder / stored).write_bytes(b"test fixture")
        with server.db() as c:
            c.execute("INSERT INTO assets VALUES(?,?,?,?)", (sku, filename, stored, int(time.time())))

    def test_fail_closed(self):
        self.assertTrue(server.checkout_ready())
        with patch.dict(os.environ, {"CHECKOUT_LIVE": "false"}):
            self.assertFalse(server.checkout_ready())
        with patch.dict(os.environ, {"PAYPAL_CLIENT_SECRET": ""}):
            self.assertFalse(server.checkout_ready())
        with patch.dict(os.environ, {"SMTP_PASSWORD": ""}):
            self.assertFalse(server.checkout_ready())

    def test_complete_bundle_and_unavailable_products(self):
        for sku, names in server.REQUIRED_FILES.items():
            self.assertFalse(server.product_ready(sku))
            for name in names[:-1]:
                self.add_asset(sku, name)
            self.assertFalse(server.product_ready(sku))
            self.add_asset(sku, names[-1])
            self.assertTrue(server.product_ready(sku))
        for sku in ("finance-pro", "boys-math-pro", "webstudio", "ia"):
            self.assertFalse(server.product_ready(sku))

    def order(self, ref="order"):
        key = "offline-test-key"
        with server.db() as c:
            c.execute("""INSERT INTO orders(ref,secret_hash,paypal_id,email,skus,total_cents,created_at)
               VALUES(?,?,?,?,?,?,?)""", (ref, hashlib.sha256(key.encode()).hexdigest(), "PAYPAL-" + ref,
                  "test@example.com", json.dumps(["cocina", "finance"]), 1698, int(time.time())))
        return key

    def completed(self, ref, merchant="testing-merchant", value="16.98", currency="USD"):
        return {"status":"COMPLETED","purchase_units":[{"reference_id":ref,
          "payee":{"merchant_id":merchant},"payments":{"captures":[{"id":"CAPTURE-"+ref,"status":"COMPLETED",
          "final_capture":True,"amount":{"currency_code":currency,"value":value}}]}}]}

    def test_verified_delivery_and_idempotency(self):
        key=self.order()
        with patch.object(server, "paypal_call", return_value=self.completed("order")) as call:
            links=server.verify_and_capture("order",key,"PAYPAL-order")
            self.assertEqual(2,len(links))
            self.assertEqual(links,server.verify_and_capture("order",key,"PAYPAL-order"))
            self.assertEqual(1,call.call_count)
        with server.db() as c:
            for sku, token in links:
                row=c.execute("""SELECT d.sku,d.expires_at,o.state FROM deliveries d
                      JOIN orders o ON o.ref=d.ref WHERE d.token_hash=?""",
                      (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
                self.assertEqual(sku,row["sku"])
                self.assertEqual("PAID",row["state"])
            self.assertEqual(2,c.execute("SELECT count(*) FROM deliveries").fetchone()[0])
        with self.assertRaises(ValueError):
            server.verify_and_capture("order","invalid","PAYPAL-order")

    def test_reject_bad_capture(self):
        for i, wrong in enumerate(({"merchant":"wrong"}, {"value":"1.00"}, {"currency":"EUR"})):
            ref="bad-"+str(i)
            key=self.order(ref)
            with patch.object(server, "paypal_call", return_value=self.completed(ref,**wrong)):
                with self.assertRaises(ValueError):
                    server.verify_and_capture(ref,key,"PAYPAL-"+ref)
        with server.db() as c:
            self.assertEqual(0,c.execute("SELECT count(*) FROM deliveries").fetchone()[0])
    def test_restart_does_not_capture_and_blocks_abandoned_order(self):
        key = self.order()
        with patch.object(server, "paypal_call", return_value={"status": "CREATED"}) as call:
            self.assertEqual({"status":"CREATED","canRetry":True}, server.check_order("order",key,"PAYPAL-order"))
            self.assertEqual({"status":"ABANDONED","canRetry":True}, server.check_order("order",key,"PAYPAL-order",restart=True))
            with self.assertRaises(ValueError):
                server.verify_and_capture("order",key,"PAYPAL-order")
            self.assertEqual(2,call.call_count)
            self.assertTrue(all(args[0][0] == "GET" for args in call.call_args_list))
    def test_restart_refuses_approved_order(self):
        key = self.order()
        with patch.object(server, "paypal_call", return_value={"status": "APPROVED"}) as call:
            result = server.check_order("order",key,"PAYPAL-order",restart=True)
            self.assertEqual("APPROVED",result["status"])
            self.assertEqual(1,call.call_count)
        with server.db() as c:
            self.assertEqual("CREATED",c.execute("SELECT state FROM orders WHERE ref='order'").fetchone()[0])
    def test_wrong_key_status(self):
        key = self.order()
        with patch.object(server, "paypal_call") as call:
            with self.assertRaises(ValueError):
                server.check_order("order","wrong","PAYPAL-order")
            call.assert_not_called()
if __name__ == "__main__":
    unittest.main()
