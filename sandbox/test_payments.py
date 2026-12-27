import copy,tempfile,unittest,sqlite3
from pathlib import Path
from payments import Store, ValidationError

class PaymentTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); p=Path(self.tmp.name); self.private=p/"private"; self.private.mkdir()
        (self.private/"fixture.txt").write_text("TEST ONLY - NOT A GUIDE")
        self.s=Store(p/"orders.sqlite",{"cocina":{"cents":849,"release":True,"file":"fixture.txt"},
                         "crm":{"cents":1675,"release":False,"file":"missing.pdf"}},"TEST-MERCHANT",self.private)
        self.o=self.s.start([{"id":"cocina","quantity":1,"client_price":0}],"buyer@example.test")
        self.s.bind_paypal(self.o["ref"],"TESTPAYPAL")
        self.data={"id":"TESTPAYPAL","status":"COMPLETED","purchase_units":[{
            "reference_id":self.o["ref"],"payee":{"merchant_id":"TEST-MERCHANT"},
            "amount":{"currency_code":"USD","value":"8.49"},
            "payments":{"captures":[{"id":"TESTCAPTURE","status":"COMPLETED","final_capture":True,
                                      "amount":{"currency_code":"USD","value":"8.49"}}]}}]}
    def tearDown(self):self.tmp.cleanup()
    def test_server_price(self):self.assertEqual(self.o["total"],849)
    def test_unreleased(self):
        with self.assertRaises(ValidationError):self.s.start([{"id":"crm","quantity":1}],"buyer@example.test")
    def test_unpaid_cannot_download(self):
        with self.assertRaises(ValidationError):self.s.downloads(self.o["ref"],self.o["secret"])
    def test_pending_no_delivery(self):
        for status in ("PENDING","DECLINED","FAILED"):
            d=copy.deepcopy(self.data);d["purchase_units"][0]["payments"]["captures"][0]["status"]=status
            self.assertEqual(self.s.accept_verified_order(d),"NOT_PAID")
        self.assertEqual(len(self.s.queued()),0)
    def test_wrong_amount(self):
        d=copy.deepcopy(self.data); d["purchase_units"][0]["payments"]["captures"][0]["amount"]["value"]="0.01"
        with self.assertRaises(ValidationError):self.s.accept_verified_order(d)
        self.assertEqual(len(self.s.queued()),0)
    def test_wrong_merchant(self):
        d=copy.deepcopy(self.data);d["purchase_units"][0]["payee"]["merchant_id"]="OTHER"
        with self.assertRaises(ValidationError):self.s.accept_verified_order(d)
    def test_unknown_order(self):
        d=copy.deepcopy(self.data);d["id"]="FORGED"
        with self.assertRaises(ValidationError):self.s.accept_verified_order(d)
    def test_paid_and_replay(self):
        for _ in range(3):self.assertEqual(self.s.accept_verified_order(self.data),"PAID")
        self.assertEqual(len(self.s.queued()),1)
        self.assertEqual(self.s.downloads(self.o["ref"],self.s.queued()[0]["token"])[0][0],"cocina")
        self.assertEqual(self.s.downloads(self.o["ref"],self.o["secret"])[0][1].read_text(),"TEST ONLY - NOT A GUIDE")
        with self.assertRaises(ValidationError):self.s.downloads(self.o["ref"],"wrong")
    def test_order_status_not_completed(self):
        d=copy.deepcopy(self.data);d["status"]="APPROVED"
        self.assertEqual(self.s.accept_verified_order(d),"NOT_PAID")
        self.assertEqual(len(self.s.queued()),0)
    def test_expired_download(self):
        self.s.accept_verified_order(self.data)
        with self.s.connect() as c:c.execute("UPDATE orders SET expires=0")
        with self.assertRaises(ValidationError):self.s.downloads(self.o["ref"],self.o["secret"])
    def test_duplicate_sku(self):
        with self.assertRaises(ValidationError):self.s.start([{"id":"cocina","quantity":1}]*2,"buyer@example.test")
if __name__=="__main__":unittest.main()
