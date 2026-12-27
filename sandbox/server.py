"""SANDBOX ONLY: protected disposable demo with a test file, no real emails or payments."""
import json, os, secrets, html, pathlib, urllib.parse, urllib.error, re
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from payments import Store,ValidationError
from paypal_sandbox import PayPalSandbox
BASE=(os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_BASE_URL") or "").rstrip("/")
DATA=pathlib.Path("/tmp/digitalguide-paypal-sandbox")
DATA.mkdir(exist_ok=True)
(DATA/"sandbox-guide.txt").write_text("The Digital Guide 101\nThis is a TEST delivery. No real money has been charged.\n",encoding="utf8")
STORE=Store(DATA/"sandbox.sqlite",{"cocina":{"cents":849,"release":True,"file":"sandbox-guide.txt"}},"",DATA)
ENV=("PAYPAL_SANDBOX_CLIENT_ID","PAYPAL_SANDBOX_CLIENT_SECRET","SANDBOX_ACCESS_CODE")
def configured(): return bool(BASE.startswith("https://") and all(os.getenv(x) for x in ENV))
def page(title,body):
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title><style>body{{background:#f5f0e5;color:#1e1c19;font:17px system-ui;margin:0}}main{{margin:10vh auto;max-width:36rem;padding:2rem}}h1{{font-size:2.55rem;line-height:1.05}}small{{font-weight:700;color:#864126}}input,button{{font:inherit;padding:.8rem;width:100%;box-sizing:border-box;margin:.4rem 0;border:1px solid #222}}button,.btn{{background:#1e1c19;color:white;display:block;padding:1rem;text-decoration:none;text-align:center}}p{{line-height:1.55}}</style><main><small>THE DIGITAL GUIDE 101 / SANDBOX ONLY</small><h1>{html.escape(title)}</h1>{body}</main></html>"""
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass # query contains ephemeral private tokens; never log
    def reply(self,status,body,typ="text/html; charset=utf-8",extra=None):
        blob=body.encode() if isinstance(body,str) else body
        self.send_response(status);self.send_header("Content-Type",typ);self.send_header("Content-Length",str(len(blob)))
        self.send_header("Cache-Control","no-store");self.send_header("Referrer-Policy","no-referrer");self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("X-Robots-Tag","noindex, nofollow")
        for k,v in (extra or {}).items(): self.send_header(k,v)
        self.end_headers();self.wfile.write(blob)
    def render(self,title,body,status=200): self.reply(status,page(title,body))
    def redirect(self,url):
        self.send_response(303);self.send_header("Location",url);self.send_header("Cache-Control","no-store");self.send_header("Referrer-Policy","no-referrer");self.end_headers()
    def do_GET(self):
        try:
            target=urllib.parse.urlsplit(self.path); q=urllib.parse.parse_qs(target.query)
            val=lambda k:q.get(k,[""])[0]
            if target.path=="/healthz":
                self.reply(200,'ok',"text/plain");return
            if target.path=="/robots.txt":
                self.reply(200,"User-agent: *\nDisallow: /\n","text/plain");return
            if target.path=="/":
                if not configured():
                    self.render("Payment test not configured","<p>Awaiting sandbox credentials and test access code. No live payments are enabled.</p>");return
                self.render("Test one guide","<p>Dinner Sorted! · $8.49 simulated USD. This only uses PayPal Sandbox. No real guide or email is sent.</p><form method=post action=/start><label>Test access code<input required type=password name=code autocomplete=off></label><button>Continue to PayPal Sandbox</button></form>");return
            if target.path=="/cancel":
                self.render("Payment cancelled","<p>No file has been unlocked. Return to the test start page.</p><a class=btn href=/>Start again</a>");return
            if target.path=="/return":
                if not configured():raise ValidationError("not configured")
                ref=val("ref"); secret=val("key");pid=val("token")
                order=STORE.return_order(ref,secret,pid)
                api=PayPalSandbox()
                if order["state"]!="PAID":
                    existing=api.lookup(pid)
                    if existing.get("status")=="APPROVED":
                        api.capture(pid,ref)
                    actual=api.lookup(pid)
                    status=STORE.accept_verified_order(actual)
                else: status="PAID"
                if status!="PAID":
                    self.render("Payment is not completed","<p>No file was unlocked. If the sandbox payment is pending, refresh later.</p>",202);return
                query=urllib.parse.urlencode({"ref":ref,"key":secret})
                self.render("Sandbox payment verified","<p>$8.49 simulated payment confirmed by PayPal. One delivery record is queued; no actual email is sent in this environment.</p><a class=btn href='/download?"+html.escape(query,quote=True)+"'>Download test file</a>");return
            if target.path=="/download":
                paths=STORE.downloads(val("ref"),val("key"))
                self.reply(200,paths[0][1].read_bytes(),"text/plain; charset=utf-8",{"Content-Disposition":"attachment; filename=sandbox-guide.txt"});return
            self.render("Not found","",404)
        except (ValidationError,ValueError,KeyError):
            self.render("Not authorized","<p>Order could not be verified; no file was released.</p><a href=/>Return to test</a>",403)
        except Exception:
            self.render("Payment connection interrupted","<p>Try refreshing the confirmation later. Do not start another payment to compensate.</p>",502)
    def do_POST(self):
        try:
            if self.path!="/start" or not configured(): return self.render("Unavailable","",403)
            n=int(self.headers.get("Content-Length","0"))
            if not 0<n<4096:return self.render("Invalid request","",400)
            form=urllib.parse.parse_qs(self.rfile.read(n).decode())
            if not secrets.compare_digest(form.get("code",[""])[0],os.environ["SANDBOX_ACCESS_CODE"]):
                return self.render("Incorrect test code","<a href=/>Try again</a>",403)
            # No real emails or paid assets in this test.
            order=STORE.start([{"id":"cocina","quantity":1}],"buyer@example.test")
            query=urllib.parse.urlencode({"ref":order["ref"],"key":order["secret"]})
            api=PayPalSandbox()
            result=api.create(order,BASE+"/return?"+query,BASE+"/cancel")
            pid=result["id"]; lookup=api.lookup(pid);units=lookup.get("purchase_units",[])
            if len(units)!=1 or units[0].get("reference_id")!=order["ref"]: raise ValidationError("bad order")
            merchant=units[0].get("payee",{}).get("merchant_id")
            if not merchant: raise ValidationError("missing merchant")
            STORE.bind_paypal(order["ref"],pid,merchant)
            url=next((x["href"] for x in result["links"] if x["rel"] in ("approve","payer-action")),None)
            parsed=urllib.parse.urlsplit(url or "")
            if parsed.scheme!="https" or parsed.hostname not in ("www.sandbox.paypal.com","sandbox.paypal.com"):raise ValidationError("bad approval URL")
            self.redirect(url)
        except Exception:
            self.render("Could not start payment","<p>Check sandbox configuration. No files were unlocked.</p><a href=/>Return</a>",502)
if __name__=="__main__":
    ThreadingHTTPServer(("0.0.0.0",int(os.getenv("PORT","10000"))),Handler).serve_forever()
