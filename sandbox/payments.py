"""Private test prototype. No live PayPal or email activation."""
from __future__ import annotations
import hashlib, json, secrets, sqlite3, time, uuid
from decimal import Decimal
from pathlib import Path

class ValidationError(ValueError): pass

def cents(value):
    try:
        d=Decimal(str(value))*100
        if not d.is_finite() or d != d.to_integral_value() or d < 0: raise ValidationError("invalid amount")
        return int(d)
    except Exception as exc:
        raise ValidationError("invalid amount") from exc

class Store:
    def __init__(self, db, catalog, merchant_id, private_dir):
        self.db=Path(db); self.catalog=catalog; self.merchant=merchant_id
        self.private=Path(private_dir).resolve()
        with self.connect() as c:
            c.executescript("""
CREATE TABLE IF NOT EXISTS orders (
 ref TEXT PRIMARY KEY, secret TEXT NOT NULL, paypal_id TEXT UNIQUE, merchant TEXT,
 email TEXT NOT NULL, items TEXT NOT NULL, total INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'CREATED', capture_id TEXT UNIQUE,
 expires INTEGER, delivery_secret_hash TEXT
);
CREATE TABLE IF NOT EXISTS delivery (
 ref TEXT PRIMARY KEY REFERENCES orders(ref), email TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'QUEUED', token TEXT NOT NULL
);
""")
    def connect(self):
        c=sqlite3.connect(self.db); c.row_factory=sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON"); return c
    def safe_path(self,sku):
        product=self.catalog.get(sku)
        if not product or not product.get("release"):
            raise ValidationError("guide not released")
        f=(self.private/product["file"]).resolve()
        if self.private not in f.parents or not f.is_file(): raise ValidationError("guide unavailable")
        return f
    def start(self,items,email):
        if not isinstance(email,str) or len(email)>254 or email.count("@")!=1 or any(x.isspace() for x in email): raise ValidationError("invalid email")
        if not isinstance(items,list) or not 1<=len(items)<=15: raise ValidationError("invalid cart")
        ids=[]; total=0
        for item in items:
            if not isinstance(item,dict) or item.get("quantity")!=1: raise ValidationError("invalid quantity")
            sku=item.get("id")
            if not isinstance(sku,str) or sku in ids: raise ValidationError("duplicate/invalid SKU")
            self.safe_path(sku); ids.append(sku); total+=self.catalog[sku]["cents"]
        ref=uuid.uuid4().hex; secret=secrets.token_urlsafe(32)
        digest=hashlib.sha256(secret.encode()).hexdigest()
        with self.connect() as c:
            c.execute("INSERT INTO orders(ref,secret,email,items,total) VALUES(?,?,?,?,?)",(ref,digest,email,json.dumps(ids),total))
        return {"ref":ref,"secret":secret,"total":total,"items":ids}
    def bind_paypal(self,ref,paypal_id,merchant=None):
        if not paypal_id: raise ValidationError("missing PayPal order ID")
        with self.connect() as c:
            cur=c.execute("UPDATE orders SET paypal_id=?,merchant=? WHERE ref=? AND paypal_id IS NULL",(paypal_id,merchant,ref))
            if not cur.rowcount: raise ValidationError("unknown/already bound order")
    def accept_verified_order(self,paypal_order):
        """Only call with HTTPS response obtained directly from PayPal, never browser data."""
        pid=paypal_order.get("id")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row=c.execute("SELECT * FROM orders WHERE paypal_id=?",(pid,)).fetchone()
            if not row: raise ValidationError("unknown order")
            units=paypal_order.get("purchase_units",[])
            if len(units)!=1: raise ValidationError("unexpected purchase units")
            u=units[0]
            if u.get("reference_id")!=row["ref"] or u.get("payee",{}).get("merchant_id")!=(row["merchant"] or self.merchant):
                raise ValidationError("wrong order reference or merchant")
            a=u.get("amount",{})
            if a.get("currency_code")!="USD" or cents(a.get("value"))!=row["total"]: raise ValidationError("order amount mismatch")
            cap=u.get("payments",{}).get("captures",[])
            if len(cap)!=1 or not cap[0].get("id"): return "NOT_PAID"
            p=cap[0]; a=p.get("amount",{})
            if a.get("currency_code")!="USD" or cents(a.get("value"))!=row["total"]: raise ValidationError("capture amount mismatch")
            if paypal_order.get("status")!="COMPLETED" or p.get("status")!="COMPLETED" or p.get("final_capture") is not True:
                return "NOT_PAID"
            # Prevent duplicate capture IDs and duplicate fulfillment, including concurrent retries.
            if row["state"]=="PAID":
                if row["capture_id"]!=p["id"]: raise ValidationError("capture mismatch")
                return "PAID"
            token=secrets.token_urlsafe(32)
            token_hash=hashlib.sha256(token.encode()).hexdigest()
            c.execute("UPDATE orders SET state='PAID',capture_id=?,expires=?,delivery_secret_hash=? WHERE ref=?",(p["id"],int(time.time())+7*86400,token_hash,row["ref"]))
            c.execute("INSERT INTO delivery(ref,email,token) VALUES(?,?,?)",(row["ref"],row["email"],token))
            return "PAID"
    def return_order(self,ref,secret,paypal_id):
        with self.connect() as c: row=c.execute("SELECT * FROM orders WHERE ref=?",(ref,)).fetchone()
        if not row or row["paypal_id"]!=paypal_id or not secrets.compare_digest(row["secret"],hashlib.sha256(secret.encode()).hexdigest()):
            raise ValidationError("return not authorized")
        return dict(row)
    def downloads(self,ref,secret):
        with self.connect() as c:
            row=c.execute("SELECT * FROM orders WHERE ref=?",(ref,)).fetchone()
        if not row or row["state"]!="PAID" or row["expires"] < int(time.time()):
            raise ValidationError("download not authorized")
        digest=hashlib.sha256(secret.encode()).hexdigest()
        if not (secrets.compare_digest(row["secret"],digest) or secrets.compare_digest(row["delivery_secret_hash"],digest)):
            raise ValidationError("download not authorized")
        return [(sku,self.safe_path(sku)) for sku in json.loads(row["items"])]
    def queued(self):
        with self.connect() as c: return c.execute("SELECT ref,email,state,token FROM delivery").fetchall()
