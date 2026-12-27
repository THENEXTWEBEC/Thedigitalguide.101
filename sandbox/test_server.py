import unittest, tempfile, threading, os, urllib.parse, urllib.request, urllib.error
from pathlib import Path
from payments import Store
import server
class FakePayPal:
    order=None
    returned=None
    captured=False
    def create(self, order, return_url,cancel_url):
        FakePayPal.order=order;FakePayPal.returned=return_url
        return {"id":"SANDBOX1","links":[{"rel":"approve","href":"https://www.sandbox.paypal.com/checkoutnow?token=SANDBOX1"}]}
    def lookup(self,pid):
        o=FakePayPal.order
        return {"id":pid,"status":"COMPLETED" if FakePayPal.captured else "APPROVED","purchase_units":[{
          "reference_id":o["ref"],"payee":{"merchant_id":"MOCK-MERCHANT"},
          "amount":{"currency_code":"USD","value":"8.49"},"payments":{"captures":[
             {"id":"CAP001","status":"COMPLETED","final_capture":True,"amount":{"currency_code":"USD","value":"8.49"}}] if FakePayPal.captured else []}}]}
    def capture(self,pid,ref): FakePayPal.captured=True;return self.lookup(pid)
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*a,**k):return None
class WebFlow(unittest.TestCase):
    def test_sandbox_http_flow(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);(p/"fixture.txt").write_text("test file only")
            server.STORE=Store(p/"orders.db",{"cocina":{"cents":849,"release":True,"file":"fixture.txt"}},"",p)
            server.BASE="https://example.test"
            server.PayPalSandbox=FakePayPal
            for name in server.ENV:os.environ[name]="mock"
            http=server.ThreadingHTTPServer(("127.0.0.1",0),server.Handler)
            th=threading.Thread(target=http.serve_forever,daemon=True);th.start()
            base=f"http://127.0.0.1:{http.server_port}"
            try:
                self.assertIn("Test one guide",urllib.request.urlopen(base).read().decode())
                form=urllib.parse.urlencode({"code":"mock"}).encode()
                opener=urllib.request.build_opener(NoRedirect())
                with self.assertRaises(urllib.error.HTTPError) as e: opener.open(base+"/start",data=form)
                self.assertEqual(e.exception.code,303)
                self.assertTrue(e.exception.headers["Location"].startswith("https://www.sandbox.paypal.com"))
                q=urllib.parse.urlsplit(FakePayPal.returned).query
                with self.assertRaises(urllib.error.HTTPError) as denied: urllib.request.urlopen(base+"/download?"+q)
                self.assertEqual(denied.exception.code,403)
                for _ in range(2):
                    self.assertIn("Sandbox payment verified",urllib.request.urlopen(base+"/return?"+q+"&token=SANDBOX1").read().decode())
                self.assertEqual(len(server.STORE.queued()),1)
                self.assertEqual(urllib.request.urlopen(base+"/download?"+q).read(),b"test file only")
            finally:http.shutdown();http.server_close()
if __name__=="__main__":unittest.main()
