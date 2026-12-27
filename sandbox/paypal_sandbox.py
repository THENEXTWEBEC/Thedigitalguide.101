"""Server-side PayPal sandbox adapter. Secrets must come from environment, never the browser."""
import os, json, base64
from urllib.request import Request,urlopen
from urllib.parse import urlencode
BASE="https://api-m.sandbox.paypal.com"
class PayPalSandbox:
    def __init__(self): 
        self.cid=os.environ["PAYPAL_SANDBOX_CLIENT_ID"]
        self.secret=os.environ["PAYPAL_SANDBOX_CLIENT_SECRET"]
    def _token(self):
        auth=base64.b64encode((self.cid+":"+self.secret).encode()).decode()
        req=Request(BASE+"/v1/oauth2/token",data=b"grant_type=client_credentials",
                    headers={"Authorization":"Basic "+auth,"Content-Type":"application/x-www-form-urlencoded"})
        with urlopen(req,timeout=15) as r: return json.load(r)["access_token"]
    def call(self,path,body=None,request_id=None):
        headers={"Authorization":"Bearer "+self._token(),"Content-Type":"application/json","Prefer":"return=representation"}
        if request_id: headers["PayPal-Request-Id"]=request_id
        req=Request(BASE+path,data=json.dumps(body).encode() if body is not None else None,headers=headers)
        with urlopen(req,timeout=20) as r: return json.load(r)
    def create(self,order,return_url,cancel_url):
        return self.call("/v2/checkout/orders",{"intent":"CAPTURE","purchase_units":[
                {"reference_id":order["ref"],"amount":{"currency_code":"USD","value":f"{order['total']/100:.2f}"}}],
                "payment_source":{"paypal":{"experience_context":{"brand_name":"The Digital Guide 101",
                  "shipping_preference":"NO_SHIPPING","user_action":"PAY_NOW","return_url":return_url,"cancel_url":cancel_url}}}},
                order["ref"]+"-c")
    def capture(self,paypal_id,ref):
        if not paypal_id.isalnum(): raise ValueError("invalid order id")
        return self.call("/v2/checkout/orders/"+paypal_id+"/capture",{},ref+"-p")
    def lookup(self,paypal_id):
        if not paypal_id.isalnum(): raise ValueError("invalid order id")
        return self.call("/v2/checkout/orders/"+paypal_id)
