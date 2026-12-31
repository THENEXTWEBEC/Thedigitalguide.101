"""Render checkout and private delivery service for The Digital Guide 101.

Mount a persistent disk at /var/data before accepting real orders. Configure PayPal
LIVE credentials and Gmail SMTP only in Render environment variables.
"""
import base64
import hashlib
import html
import hmac
import json
import mimetypes
import os
import pathlib
import secrets
import smtplib
import sqlite3
import ssl
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(os.getenv("DATA_DIR", "/var/data"))
GUIDES = ROOT / "guides"
DB = ROOT / "digitalguide.sqlite3"
ROOT.mkdir(parents=True, exist_ok=True)
GUIDES.mkdir(parents=True, exist_ok=True)
BASE_URL = (os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
SITE_ORIGINS = {x.strip().rstrip("/") for x in os.getenv(
    "SITE_ORIGINS", "https://thedigitalguide101.com,https://www.thedigitalguide101.com"
).split(",") if x.strip()}
PAYPAL_API = "https://api-m.paypal.com"
UPLOAD_KEY = os.getenv("ADMIN_UPLOAD_KEY", "")
MAX_UPLOAD = 100 * 1024 * 1024
ALLOWED_EXTENSIONS = {".pdf", ".xlsx", ".xls", ".html", ".zip", ".csv", ".txt"}
CATALOG = {
    "cocina": {"title": "Dinner Sorted!", "cents": 849, "enabled": True},
    "frenchie": {"title": "The Happy Dog Kitchen", "cents": 849, "enabled": True},
    "finance": {"title": "Girl Math Basic", "cents": 849, "enabled": True},
    "finance-diy": {"title": "Girl Math DIY", "cents": 1675, "enabled": True},
    "finance-pro": {"title": "Girl Math Pro", "cents": 4935, "enabled": False},
    "boys-math": {"title": "Smart Money Basic", "cents": 849, "enabled": True},
    "boys-math-diy": {"title": "Smart Money DIY", "cents": 1675, "enabled": True},
    "boys-math-pro": {"title": "Smart Money Pro", "cents": 4935, "enabled": False},
    "casa": {"title": "The 7-Day Home Reset", "cents": 675, "enabled": True},
    "viajes": {"title": "The Stress Free Travel Planner", "cents": 675, "enabled": True},
    "crm": {"title": "Get Your CRM Running!", "cents": 1675, "enabled": True},
    "flight": {"title": "Plane Spotter!", "cents": 849, "enabled": True},
    "fuel-move": {"title": "Eat. Lift. Repeat.", "cents": 1199, "enabled": True},
    "webstudio": {"title": "Web Studio Blueprint", "cents": 14975, "enabled": False},
    "ia": {"title": "Build Your First Business Dashboard", "cents": 4935, "enabled": False},
}

# Exact completed deliverable bundles. A partial upload is never sellable.
REQUIRED_FILES = {
    "cocina": [
        "Dinner-Sorted-Cookbook.pdf"
    ],
    "frenchie": [
        "The-Happy-Dog-Kitchen-Cookbook.pdf"
    ],
    "finance": [
        "Girl-Math-Budget-Planner-Guide.pdf",
        "Girl-Math-Budget-Planner.xlsx"
    ],
    "finance-diy": [
        "Girl-Math-DIY.pdf",
        "Girl-Math-Master-Prompt.txt"
    ],
    "boys-math": [
        "Smart-Money-Budget-Planner-Guide.pdf",
        "Smart-Money-Budget-Planner.xlsx"
    ],
    "boys-math-diy": [
        "Smart-Money-DIY.pdf",
        "Smart-Money-Master-Prompt.txt",
        "smart-money.html"
    ],
    "casa": [
        "The-7-Day-Home-Reset.pdf"
    ],
    "viajes": [
        "The-Stress-Free-Travel-Planner.pdf"
    ],
    "crm": [
        "Get-Your-CRM-Running.pdf",
        "Get-Your-CRM-Running-Master-Prompt.txt"
    ],
    "flight": [
        "Plane-Spotter-Ebook.pdf"
    ],
    "fuel-move": [
        "Eat-Lift-Repeat-Nutrition-Guide.pdf"
    ]
}
MAIL_LOCK = threading.Lock()
MAIL_WAKE = threading.Event()
TOKEN_LOCK = threading.Lock()
TOKEN_CACHE = (None, 0)
ORDER_LOCKS = [threading.RLock() for _ in range(64)]
STORE = 'https://thedigitalguide101.com'

def db():
    c = sqlite3.connect(DB, timeout=20)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA busy_timeout=20000")
    return c

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS orders (
          ref TEXT PRIMARY KEY,
          secret_hash TEXT NOT NULL,
          paypal_id TEXT UNIQUE,
          email TEXT NOT NULL,
          skus TEXT NOT NULL,
          total_cents INTEGER NOT NULL,
          state TEXT NOT NULL DEFAULT 'CREATED',
          capture_id TEXT UNIQUE,
          created_at INTEGER NOT NULL,
          paid_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS assets (
          sku TEXT NOT NULL,
          filename TEXT NOT NULL,
          stored_name TEXT NOT NULL,
          uploaded_at INTEGER NOT NULL,
          PRIMARY KEY(sku, filename)
        );
        CREATE TABLE IF NOT EXISTS deliveries (
          token_hash TEXT PRIMARY KEY,
          ref TEXT NOT NULL REFERENCES orders(ref),
          sku TEXT NOT NULL,
          expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS mail_state (
          ref TEXT PRIMARY KEY REFERENCES orders(ref),
          sent_at INTEGER
        );
        """)

def cents(value):
    from decimal import Decimal, InvalidOperation
    try:
        n = Decimal(str(value)) * 100
        if n != n.to_integral_value() or n < 0:
            raise ValueError("invalid amount")
        return int(n)
    except Exception as exc:
        raise ValueError("invalid amount") from exc

def assets_for(sku):
    with db() as c:
        rows = c.execute("SELECT filename, stored_name FROM assets WHERE sku=? ORDER BY filename", (sku,)).fetchall()
    out = []
    for row in rows:
        p = (GUIDES / sku / row["stored_name"]).resolve()
        if GUIDES.resolve() not in p.parents or not p.is_file():
            continue
        out.append((row["filename"], p))
    return out

def product_ready(sku):
    product = CATALOG.get(sku, {})
    required = REQUIRED_FILES.get(sku)
    return bool(product.get("enabled") and required and set(required) <= {name for name, _ in assets_for(sku)})

def checkout_ready():
    keys = ("PAYPAL_CLIENT_ID", "PAYPAL_CLIENT_SECRET", "PAYPAL_MERCHANT_ID")
    return bool(BASE_URL.startswith("https://") and all(os.getenv(k) for k in keys)
                and len(os.getenv("DELIVERY_SECRET_KEY", "")) >= 32 and smtp_ready()
                and os.getenv("CHECKOUT_LIVE", "").lower() == "true")

def paypal_token():
    global TOKEN_CACHE
    with TOKEN_LOCK:
        if TOKEN_CACHE[0] and time.monotonic() < TOKEN_CACHE[1]:
            return TOKEN_CACHE[0]
        cid, secret = os.getenv("PAYPAL_CLIENT_ID", ""), os.getenv("PAYPAL_CLIENT_SECRET", "")
        if not cid or not secret:
            raise RuntimeError("PayPal live credentials are not configured")
        auth = base64.b64encode((cid + ":" + secret).encode()).decode()
        req = urllib.request.Request(PAYPAL_API + "/v1/oauth2/token", data=b"grant_type=client_credentials",
            headers={"Authorization": "Basic " + auth, "Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=20) as r:
            result = json.load(r)
        TOKEN_CACHE = (result["access_token"], time.monotonic() + max(0, int(result.get("expires_in", 0)) - 60))
        return TOKEN_CACHE[0]

def paypal_call(method, path, payload=None, request_id=None):
    token = paypal_token()
    body = None if payload is None else json.dumps(payload).encode()
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "Prefer": "return=representation"}
    if request_id:
        headers["PayPal-Request-Id"] = request_id
    req = urllib.request.Request(PAYPAL_API + path, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.load(r)

def delivery_token(ref, sku):
    secret = os.getenv("DELIVERY_SECRET_KEY", "")
    if len(secret) < 32:
        raise RuntimeError("DELIVERY_SECRET_KEY must be at least 32 characters")
    raw = hmac.new(secret.encode(), (ref + ":" + sku).encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")

def order_lock(ref):
    return ORDER_LOCKS[hash(ref) % len(ORDER_LOCKS)]

def authenticated_order(ref, secret, paypal_id):
    with db() as c:
        row = c.execute("SELECT * FROM orders WHERE ref=?", (ref,)).fetchone()
    if not row or not secrets.compare_digest(row["secret_hash"], hashlib.sha256(secret.encode()).hexdigest()):
        raise ValueError("order not found")
    if row["paypal_id"] != paypal_id:
        raise ValueError("PayPal order mismatch")
    return row

def confirmation_url(ref, key, pid):
    return BASE_URL + "/return?" + urllib.parse.urlencode({"ref": ref, "key": key, "token": pid})

def check_order(ref, key, pid, restart=False):
    # Read-only verification unless the buyer explicitly restarts an unpaid order.
    # Capture and restart share a per-order lock; an abandoned order cannot be captured later.
    with order_lock(ref):
        row = authenticated_order(ref, key, pid)
        if row["state"] == "PAID":
            return {"status": "COMPLETED", "confirmationUrl": confirmation_url(ref, key, pid)}
        if row["state"] == "ABANDONED":
            return {"status": "ABANDONED", "canRetry": True}
        current = paypal_call("GET", "/v2/checkout/orders/" + urllib.parse.quote(pid, safe=""))
        status = current.get("status", "UNKNOWN")
        if status in ("CREATED", "SAVED", "PAYER_ACTION_REQUIRED", "VOIDED"):
            if restart:
                with db() as c:
                    c.execute("UPDATE orders SET state='ABANDONED' WHERE ref=? AND state='CREATED'", (ref,))
                return {"status": "ABANDONED", "canRetry": True}
            return {"status": status, "canRetry": True}
        if status in ("APPROVED", "COMPLETED"):
            return {"status": "APPROVED", "confirmationUrl": confirmation_url(ref, key, pid)}
        return {"status": "UNKNOWN", "canRetry": False}

def verify_and_capture(ref, secret, paypal_id):
    with order_lock(ref):
        return _verify_and_capture(ref, secret, paypal_id)

def _verify_and_capture(ref, secret, paypal_id):
    row = authenticated_order(ref, secret, paypal_id)
    if row["state"] == "ABANDONED":
        raise ValueError("order abandoned")
    if row["state"] != "PAID":
        current = paypal_call("GET", "/v2/checkout/orders/" + urllib.parse.quote(paypal_id, safe=""))
        if current.get("status") == "APPROVED":
            current = paypal_call("POST", "/v2/checkout/orders/" + urllib.parse.quote(paypal_id, safe="") + "/capture",
                                  {}, ref + "-capture")
        if current.get("status") != "COMPLETED":
            raise ValueError("payment not completed")
        units = current.get("purchase_units", [])
        if len(units) != 1:
            raise ValueError("unexpected purchase units")
        unit = units[0]
        expected_merchant = os.getenv("PAYPAL_MERCHANT_ID", "")
        payee = unit.get("payee", {}).get("merchant_id", "")
        amount = unit.get("payments", {}).get("captures", [])
        if unit.get("reference_id") != ref or not expected_merchant or payee != expected_merchant:
            raise ValueError("payment merchant or order reference mismatch")
        if len(amount) != 1 or amount[0].get("status") != "COMPLETED":
            raise ValueError("capture not completed")
        captured = amount[0]
        if captured.get("final_capture") is not True or captured.get("amount", {}).get("currency_code") != "USD" or cents(captured.get("amount", {}).get("value")) != row["total_cents"]:
            raise ValueError("captured amount mismatch")
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            old = c.execute("SELECT state,capture_id FROM orders WHERE ref=?", (ref,)).fetchone()
            if old["state"] != "PAID":
                c.execute("UPDATE orders SET state='PAID',capture_id=?,paid_at=? WHERE ref=?",
                          (captured["id"], int(time.time()), ref))
                for sku in json.loads(row["skus"]):
                    token = delivery_token(ref, sku)
                    c.execute("INSERT INTO deliveries(token_hash,ref,sku,expires_at) VALUES(?,?,?,?)",
                              (hashlib.sha256(token.encode()).hexdigest(), ref, sku, int(time.time()) + 7*86400))
            elif old["capture_id"] != captured["id"]:
                raise ValueError("capture mismatch")
    with db() as c:
        paid = c.execute("SELECT skus FROM orders WHERE ref=? AND state='PAID'", (ref,)).fetchone()
    MAIL_WAKE.set()
    return [(sku, delivery_token(ref, sku)) for sku in json.loads(paid["skus"])]

def smtp_ready():
    return all(os.getenv(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "MAIL_FROM"))

def send_email(ref, email, links):
    with MAIL_LOCK:
        return _send_email(ref, email, links)

def _send_email(ref, email, links):
    if not smtp_ready():
        return False
    with db() as c:
        sent = c.execute("SELECT sent_at FROM mail_state WHERE ref=?", (ref,)).fetchone()
        if sent and sent["sent_at"]:
            return True
    lines = ["Your Digital Guide 101 purchase is ready.", "", "Download links (available for 7 days):", ""]
    for sku, token in links:
        lines.append(CATALOG[sku]["title"] + ": " + BASE_URL + "/download/" + urllib.parse.quote(token, safe=""))
    lines += ["", "If you need help, reply to this email."]
    msg = EmailMessage()
    msg["Subject"] = "Your Digital Guide 101 downloads"
    msg["From"] = os.getenv("MAIL_FROM")
    msg["To"] = email
    msg.set_content("\n".join(lines))
    host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    port = int(os.getenv("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=25) as s:
        s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD"))
        s.send_message(msg)
    with db() as c:
        c.execute("INSERT INTO mail_state(ref,sent_at) VALUES(?,?) ON CONFLICT(ref) DO UPDATE SET sent_at=excluded.sent_at",
                  (ref, int(time.time())))
    return True

def mail_retry_loop():
    # A completed payment remains deliverable even if the first SMTP attempt fails.
    while True:
        try:
            if smtp_ready() and BASE_URL:
                with db() as c:
                    rows = c.execute("""SELECT o.ref,o.email,o.skus FROM orders o
                      LEFT JOIN mail_state m ON m.ref=o.ref
                      WHERE o.state='PAID' AND m.sent_at IS NULL
                        AND o.paid_at > ? ORDER BY o.paid_at LIMIT 20""",
                      (int(time.time()) - 7*86400,)).fetchall()
                for row in rows:
                    try:
                        links = [(sku, delivery_token(row["ref"], sku)) for sku in json.loads(row["skus"])]
                        send_email(row["ref"], row["email"], links)
                    except Exception:
                        pass
        except Exception:
            pass
        MAIL_WAKE.wait(120)
        MAIL_WAKE.clear()

def esc(x):
    return html.escape(str(x), quote=True)

class Handler(BaseHTTPRequestHandler):
    server_version = "DigitalGuideDelivery/1.0"
    def log_message(self, fmt, *args):
        # Never log query strings because PayPal return links contain an order secret.
        path = self.path.split("?", 1)[0]
        if path.startswith(("/download/", "/file/")):
            path = "/" + path.split("/")[1] + "/[redacted]"
        print("%s %s" % (self.address_string(), path))

    def headers_base(self, typ="text/html; charset=utf-8", length=None):
        self.send_header("Content-Type", typ)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        if length is not None:
            self.send_header("Content-Length", str(length))
        origin = self.headers.get("Origin", "").rstrip("/")
        if origin in SITE_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("X-Frame-Options", "DENY")

    def reply(self, status, body, typ="text/html; charset=utf-8", extra=None):
        blob = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.headers_base(typ, len(blob))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(blob)

    def page(self, title, body, status=200):
        self.reply(status, "<!doctype html><html lang='en'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>" +
                   esc(title) + "</title><style>body{font:17px system-ui;background:#f5f0e5;color:#1e1c19;margin:0}main{max-width:42rem;margin:10vh auto;padding:2rem}a{color:#663521}li{margin:1rem 0}</style><main><p><strong>THE DIGITAL GUIDE 101</strong></p><h1>" +
                   esc(title) + "</h1>" + body + "</main></html>")

    def redirect(self, url):
        self.send_response(303)
        self.send_header("Location", url)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()

    def do_OPTIONS(self):
        origin = self.headers.get("Origin", "").rstrip("/")
        self.send_response(204)
        if origin in SITE_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        try:
            u = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path == "/healthz":
                return self.reply(200, b"ok", "text/plain; charset=utf-8")
            if u.path == "/api/catalog":
                ready = checkout_ready()
                return self.reply(200, json.dumps({"ready": ready, "products": {sku: {"title": p["title"], "cents": p["cents"], "available": ready and product_ready(sku)} for sku, p in CATALOG.items()}}), "application/json")
            if u.path == "/api/payment-config":
                if not checkout_ready():
                    return self.reply(503, '{"error":"Checkout unavailable."}', "application/json")
                # Wallet remains disabled until the merchant and production domain are verified.
                apple_country = os.getenv("APPLE_PAY_MERCHANT_COUNTRY", "").strip().upper()
                return self.reply(200, json.dumps({
                    "clientId": os.getenv("PAYPAL_CLIENT_ID"), "currency": "USD",
                    "applePayEnabled": os.getenv("APPLE_PAY_LIVE", "").lower() == "true",
                    "applePayMerchantCountry": apple_country if len(apple_country) == 2 and apple_country.isascii() and apple_country.isalpha() else ""
                }), "application/json")
            if u.path == "/":
                return self.page("Private delivery service", "<p>The checkout and delivery API is online.</p>")
            if u.path == "/cancel":
                return self.page("Checkout cancelled", "<p>No files were unlocked. You can return to the guide store.</p>")
            if u.path == "/return":
                ref, key, pid = q.get("ref", [""])[0], q.get("key", [""])[0], q.get("token", [""])[0]
                try:
                    links = verify_and_capture(ref, key, pid)
                except ValueError as exc:
                    if str(exc) in ("payment not completed", "order abandoned"):
                        row = authenticated_order(ref, key, pid)
                        back = STORE + "/checkout.html?" + urllib.parse.urlencode({"items": ",".join(json.loads(row["skus"]))})
                        return self.page("Payment not completed", "<p>No download has been unlocked. Return to checkout to check the order or try again.</p><p><a href='" + esc(back) + "'>Return to checkout</a></p>", 409)
                    raise
                with db() as c:
                    sent = c.execute("SELECT sent_at FROM mail_state WHERE ref=?", (ref,)).fetchone()
                items = "".join("<li><a href='/download/" + esc(t) + "'>" + esc(CATALOG[sku]["title"]) + " &mdash; Download</a></li>" for sku, t in links)
                note = "<p>We also emailed your receipt and private download links.</p>" if sent and sent["sent_at"] else "<p>Your files are ready below. Your receipt and private download links are being emailed separately.</p>"
                return self.page("Payment confirmed", note + "<ul>" + items + "</ul><p>Download links are valid for 7 days.</p><p><a href='" + STORE + "/'>Back to store</a></p>")
            if u.path.startswith("/download/"):
                token = u.path.rsplit("/", 1)[-1]
                digest = hashlib.sha256(token.encode()).hexdigest()
                with db() as c:
                    row = c.execute("""SELECT d.sku,d.expires_at,o.state FROM deliveries d
                        JOIN orders o ON o.ref=d.ref
                        WHERE d.token_hash=?""", (digest,)).fetchone()
                    assets = c.execute("SELECT filename,stored_name FROM assets WHERE sku=? ORDER BY filename",
                                       (row["sku"],)).fetchall() if row else []
                if not row or row["state"] != "PAID" or row["expires_at"] < int(time.time()) or not assets:
                    return self.page("Link unavailable", "<p>This download link is invalid, expired, or no longer available.</p>", 404)
                if len(assets) > 1:
                    links = "".join("<li><a href='/file/" + esc(token) + "/" + urllib.parse.quote(a["stored_name"], safe="") + "'>" + esc(a["filename"]) + "</a></li>" for a in assets)
                    return self.page("Your files", "<ul>" + links + "</ul><p>Links expire 7 days after purchase.</p>")
                return self.send_asset(row["sku"], assets[0]["filename"], assets[0]["stored_name"])
            if u.path.startswith("/file/"):
                parts = u.path.split("/")
                if len(parts) != 4:
                    return self.page("Not found", "", 404)
                token, stored = urllib.parse.unquote(parts[2]), urllib.parse.unquote(parts[3])
                digest = hashlib.sha256(token.encode()).hexdigest()
                with db() as c:
                    row = c.execute("""SELECT d.sku,d.expires_at,o.state FROM deliveries d
                        JOIN orders o ON o.ref=d.ref WHERE d.token_hash=?""", (digest,)).fetchone()
                    asset = c.execute("SELECT filename,stored_name FROM assets WHERE sku=? AND stored_name=?",
                                      (row["sku"], stored)).fetchone() if row else None
                if not row or not asset or row["state"] != "PAID" or row["expires_at"] < int(time.time()):
                    return self.page("Link unavailable", "", 404)
                return self.send_asset(row["sku"], asset["filename"], asset["stored_name"])
            if u.path == "/admin":
                return self.admin_page()
            if u.path == "/admin/config":
                if not self.authorized_admin():
                    return self.reply(401, "Unauthorized", "text/plain")
                missing = [k for k in ("PAYPAL_CLIENT_ID", "PAYPAL_CLIENT_SECRET", "PAYPAL_MERCHANT_ID", "DELIVERY_SECRET_KEY", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "MAIL_FROM", "CHECKOUT_LIVE") if not os.getenv(k)]
                return self.reply(200, json.dumps({"ready": checkout_ready(), "missing": missing, "required_files": REQUIRED_FILES, "products_ready": {sku: product_ready(sku) for sku in CATALOG}}), "application/json")
            if u.path == "/admin/assets":
                if not self.authorized_admin():
                    return self.reply(401, "Unauthorized", "text/plain")
                data = {sku: [n for n, _ in assets_for(sku)] for sku in CATALOG}
                return self.reply(200, json.dumps(data), "application/json")
            return self.page("Not found", "", 404)
        except Exception:
            return self.page("Could not complete this request", "<p>Please retry in a moment. If your payment completed, contact the store before paying again.</p>", 502)

    def send_asset(self, sku, filename, stored):
        p = (GUIDES / sku / stored).resolve()
        if GUIDES.resolve() not in p.parents or not p.is_file():
            return self.page("File unavailable", "", 404)
        typ = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        blob = p.read_bytes()
        return self.reply(200, blob, typ, {"Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(filename)})

    def authorized_admin(self):
        provided = self.headers.get("X-Upload-Key", "")
        return bool(UPLOAD_KEY and provided and secrets.compare_digest(provided, UPLOAD_KEY))

    def admin_page(self):
        body = """<p>Use this private upload screen to add paid deliverables. Access requires the Render secret ADMIN_UPLOAD_KEY.</p>
        <label>Admin key<br><input id="key" type="password" autocomplete="off" style="width:100%;padding:10px"></label>
        <p>Product<br><select id="sku" style="width:100%;padding:10px"></select></p>
        <p>File<br><input id="file" type="file"></p><button id="send">Upload</button>
        <hr><h2>Bulk upload / Carga por lote</h2>
        <p>Select the prepared private folder with the finished deliverables. Files will be matched to products by their exact approved filenames.</p>
        <p><input id="batch" type="file" webkitdirectory multiple><br><span id="batch-preview" role="status">No folder selected</span></p>
        <button id="batch-send" disabled>Upload all selected files</button><pre id="batch-result" aria-live="polite" style="white-space:pre-wrap"></pre>
        <pre id="result"></pre>
        <script>
        const sel=document.querySelector('#sku');
        document.querySelector('#key').addEventListener('change',async()=>{const r=await fetch('/admin/assets',{headers:{'X-Upload-Key':document.querySelector('#key').value}});if(!r.ok){document.querySelector('#result').textContent='Admin key not accepted';return;}const x=await r.json();sel.replaceChildren();for(const [id,files] of Object.entries(x)){const o=document.createElement('option');o.value=id;o.textContent=id+' — '+(files.length?files.join(', '):'no files uploaded');sel.append(o);}});
        document.querySelector('#send').onclick=async()=>{const f=document.querySelector('#file').files[0], key=document.querySelector('#key').value, sku=sel.value;
        if(!f||!key)return;const r=await fetch('/admin/upload?sku='+encodeURIComponent(sku)+'&filename='+encodeURIComponent(f.name),{method:'POST',headers:{'X-Upload-Key':key,'Content-Type':'application/octet-stream'},body:f});document.querySelector('#result').textContent=await r.text();if(r.ok)document.querySelector('#key').dispatchEvent(new Event('change'));};
        const batch=document.querySelector('#batch'), batchSend=document.querySelector('#batch-send'), batchResult=document.querySelector('#batch-result'), preview=document.querySelector('#batch-preview');
        batch.addEventListener('change',()=>{const fs=Array.from(batch.files);batchSend.disabled=!fs.length;preview.textContent=fs.length+' files selected ('+(fs.reduce((n,f)=>n+f.size,0)/1024/1024).toFixed(1)+' MB).';batchResult.textContent='';});
        batchSend.onclick=async()=>{
          const fs=Array.from(batch.files), key=document.querySelector('#key').value;
          if(!key||!fs.length){batchResult.textContent='Enter the admin key and select a folder.';return;}
          batchSend.disabled=true;batch.disabled=true;document.querySelector('#send').disabled=true;document.querySelector('#key').disabled=true;
          let done=0;
          try{
            const headers={'X-Upload-Key':key};
            const conf=await fetch('/admin/config',{headers,cache:'no-store'});
            if(!conf.ok)throw new Error('Admin key not accepted.');
            const config=await conf.json();
            const mapping=new Map(), ambiguous=new Set();
            for(const [sku,names] of Object.entries(config.required_files||{})){
              for(const name of names){if(mapping.has(name))ambiguous.add(name);else mapping.set(name,sku);}
            }
            const seen=new Set();
            for(const f of fs){
              if(!mapping.has(f.name)||ambiguous.has(f.name)||seen.has(f.name)||!f.size||f.size>100*1024*1024)throw new Error('Unexpected, duplicate, empty, or oversized file: '+f.name);
              seen.add(f.name);
            }
            batchResult.textContent='Verified '+fs.length+' filenames. Uploading...';
            for(const f of fs){
              const sku=mapping.get(f.name);
              batchResult.textContent='Uploading '+(done+1)+' / '+fs.length+' — '+f.name;
              const r=await fetch('/admin/upload?sku='+encodeURIComponent(sku)+'&filename='+encodeURIComponent(f.name),{method:'POST',headers:{...headers,'Content-Type':'application/octet-stream'},body:f});
              if(!r.ok)throw new Error('Upload failed for '+f.name+' (HTTP '+r.status+').');
              done++;
            }
            const check=await fetch('/admin/assets',{headers,cache:'no-store'});
            if(!check.ok)throw new Error('Uploads completed but inventory could not be confirmed.');
            const assets=await check.json();
            for(const f of fs){if(!Array.isArray(assets[mapping.get(f.name)])||!assets[mapping.get(f.name)].includes(f.name))throw new Error('Inventory did not confirm '+f.name);}
            batchResult.textContent='Complete: '+done+' of '+fs.length+' files uploaded and verified on the private server.';
            document.querySelector('#key').dispatchEvent(new Event('change'));
          }catch(err){batchResult.textContent='Stopped after '+done+' of '+fs.length+' files. '+String(err.message||err);}
          finally{batch.disabled=false;batchSend.disabled=!batch.files.length;document.querySelector('#send').disabled=false;document.querySelector('#key').disabled=false;}
        };
        </script>"""
        return self.page("Guide file upload", body)

    def do_POST(self):
        try:
            u = urllib.parse.urlsplit(self.path)
            if u.path in ("/api/checkout/status", "/api/checkout/restart", "/api/checkout/capture"):
                if self.headers.get("Origin", "").rstrip("/") not in SITE_ORIGINS:
                    return self.reply(403, '{"error":"origin not allowed"}', "application/json")
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 < n <= 4096:
                    return self.reply(400, '{"error":"invalid request"}', "application/json")
                data = json.loads(self.rfile.read(n))
                ref, key, pid = (data.get(k, "") for k in ("ref", "key", "orderId"))
                if not all(isinstance(x, str) and 0 < len(x) <= 128 for x in (ref, key, pid)):
                    return self.reply(400, '{"error":"invalid order"}', "application/json")
                if u.path != "/api/checkout/capture":
                    result = check_order(ref, key, pid, restart=u.path.endswith("/restart"))
                    return self.reply(200, json.dumps(result), "application/json")
                verify_and_capture(ref, key, pid)
                return self.reply(200, json.dumps({"status": "COMPLETED", "confirmationUrl": confirmation_url(ref, key, pid)}), "application/json")
            if u.path == "/api/checkout":
                if not checkout_ready():
                    return self.reply(503, '{"error":"Checkout is not available yet."}', "application/json")
                if self.headers.get("Origin", "").rstrip("/") not in SITE_ORIGINS:
                    return self.reply(403, '{"error":"origin not allowed"}', "application/json")
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 < n <= 20000:
                    return self.reply(400, '{"error":"invalid request"}', "application/json")
                data = json.loads(self.rfile.read(n))
                email = data.get("email", "")
                items = data.get("items", [])
                if not isinstance(email, str) or len(email) > 254 or email.count("@") != 1 or any(ch.isspace() for ch in email):
                    return self.reply(400, '{"error":"Enter a valid email address."}', "application/json")
                if not isinstance(items, list) or not 1 <= len(items) <= 15:
                    return self.reply(400, '{"error":"Invalid cart."}', "application/json")
                skus, total = [], 0
                for item in items:
                    sku = item.get("id") if isinstance(item, dict) else None
                    product = CATALOG.get(sku)
                    if not product or not product_ready(sku) or sku in skus or item.get("quantity") != 1:
                        return self.reply(400, '{"error":"A guide in your cart is unavailable."}', "application/json")
                    skus.append(sku)
                    total += product["cents"]
                mode = data.get("mode", "redirect")
                if mode not in ("redirect", "sdk"):
                    return self.reply(400, '{"error":"Invalid checkout method."}', "application/json")
                if (mode == "sdk" or "expectedTotalCents" in data) and data.get("expectedTotalCents") != total:
                    return self.reply(409, '{"error":"Prices changed. Reload checkout."}', "application/json")
                ref, key = uuid.uuid4().hex, secrets.token_urlsafe(32)
                with db() as c:
                    c.execute("INSERT INTO orders(ref,secret_hash,email,skus,total_cents,created_at) VALUES(?,?,?,?,?,?)",
                              (ref, hashlib.sha256(key.encode()).hexdigest(), email, json.dumps(skus), total, int(time.time())))
                ret = BASE_URL + "/return?" + urllib.parse.urlencode({"ref": ref, "key": key})
                payload = {
                    "intent": "CAPTURE",
                    "purchase_units": [{"reference_id": ref, "payee": {"merchant_id": os.getenv("PAYPAL_MERCHANT_ID", "")},
                        "amount": {"currency_code": "USD", "value": "%.2f" % (total / 100)}}]
                }
                if mode == "sdk":
                    # Leave the payment source unspecified so either guest card or wallet can approve.
                    payload["application_context"] = {"brand_name": "The Digital Guide 101",
                        "shipping_preference": "NO_SHIPPING", "user_action": "PAY_NOW"}
                else:
                    payload["payment_source"] = {"paypal": {"experience_context": {
                        "brand_name": "The Digital Guide 101", "shipping_preference": "NO_SHIPPING",
                        "user_action": "PAY_NOW", "landing_page": "BILLING",
                        "return_url": ret, "cancel_url": STORE + "/checkout.html?" + urllib.parse.urlencode({"items": ",".join(skus), "cancelled": "1"})}}}
                result = paypal_call("POST", "/v2/checkout/orders", payload, ref + "-create")
                pid = result.get("id")
                if not isinstance(pid, str) or not pid:
                    return self.reply(502, '{"error":"PayPal did not return an order ID."}', "application/json")
                with db() as c:
                    c.execute("UPDATE orders SET paypal_id=? WHERE ref=?", (pid, ref))
                if mode == "sdk":
                    return self.reply(200, json.dumps({"orderId": pid, "ref": ref, "key": key}), "application/json")
                approve = next((x.get("href") for x in result.get("links", []) if x.get("rel") in ("approve", "payer-action")), "")
                parsed = urllib.parse.urlsplit(approve)
                if parsed.scheme != "https" or parsed.hostname not in ("www.paypal.com", "paypal.com"):
                    return self.reply(502, '{"error":"PayPal did not return a valid checkout link."}', "application/json")
                return self.reply(200, json.dumps({"checkoutUrl": approve, "orderId": pid, "ref": ref, "key": key}), "application/json")
            if u.path == "/admin/upload":
                if not self.authorized_admin():
                    return self.reply(401, "Unauthorized", "text/plain")
                q = urllib.parse.parse_qs(u.query)
                sku, filename = q.get("sku", [""])[0], q.get("filename", [""])[0]
                safe_name = pathlib.Path(filename).name
                if sku not in CATALOG or not safe_name or safe_name != filename or pathlib.Path(safe_name).suffix.lower() not in ALLOWED_EXTENSIONS:
                    return self.reply(400, "Invalid product or filename", "text/plain")
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 < n <= MAX_UPLOAD:
                    return self.reply(413, "File must be between 1 byte and 100 MB", "text/plain")
                folder = GUIDES / sku
                folder.mkdir(parents=True, exist_ok=True)
                stored = secrets.token_hex(8) + pathlib.Path(safe_name).suffix.lower()
                temp = folder / (stored + ".upload")
                remaining = n
                with temp.open("wb") as f:
                    while remaining:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise ValueError("incomplete upload")
                        f.write(chunk)
                        remaining -= len(chunk)
                temp.replace(folder / stored)
                with db() as c:
                    c.execute("""INSERT INTO assets(sku,filename,stored_name,uploaded_at) VALUES(?,?,?,?)
                        ON CONFLICT(sku,filename) DO UPDATE SET stored_name=excluded.stored_name,uploaded_at=excluded.uploaded_at""",
                        (sku, safe_name, stored, int(time.time())))
                return self.reply(200, "Uploaded " + safe_name, "text/plain")
            return self.reply(404, "Not found", "text/plain")
        except Exception:
            return self.reply(502, '{"error":"Could not start checkout. Please retry."}', "application/json")

def main():
    init_db()
    threading.Thread(target=mail_retry_loop, daemon=True).start()
    port = int(os.getenv("PORT", "10000"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()

if __name__ == "__main__":
    main()
