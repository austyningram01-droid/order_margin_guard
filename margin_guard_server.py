import dashboard
import os, json
DB_PATH = os.environ.get("DB_PATH", getattr(dashboard, "DB_PATH", "margin_guard.db")).strip() or "margin_guard.db"
from profit_db import (
    init_profit_tables,
    get_or_create_shop_settings,
    save_order_breakdown,
    get_recent_discount_losses,
    log_guardrail_event,
)
from profit_engine import extract_shipping_paid
from discount_guard import evaluate_discount_killswitch
init_profit_tables(DB_PATH)
if os.path.dirname(DB_PATH):
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
os.makedirs("config", exist_ok=True)
os.makedirs("logs", exist_ok=True)
if not os.path.exists("sku_cogs.json"):
    with open("sku_cogs.json", "w") as _f:
        json.dump({}, _f)
if not os.path.exists("settings.json"):
    with open("settings.json", "w") as _f:
        json.dump({
            "shopify_store_url": os.environ.get("SHOPIFY_STORE_URL", ""),
            "shopify_access_token": os.environ.get("SHOPIFY_ACCESS_TOKEN", ""),
            "shopify_shared_secret": os.environ.get("SHOPIFY_SHARED_SECRET", ""),
            "discord_webhook_url": os.environ.get("DISCORD_WEBHOOK_URL", "")
        }, _f)

import warnings
warnings.filterwarnings("ignore")

import json, csv, os, urllib3
from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import datetime, timezone

http = urllib3.PoolManager()
SETTINGS_FILE = "settings.json"
COGS_FILE = "sku_cogs.json"
LEDGER_FILE = "logs/daily_profit_ledger.csv"

with open(COGS_FILE, "r") as f:
    SKU_COSTS = json.load(f)

with open(SETTINGS_FILE, "r") as f:
    SETTINGS = json.load(f)


def evaluate_order_margin(order: dict) -> dict:
    rev = float(order.get("total_price", 0.0))
    disc = float(order.get("total_discounts", 0.0))
    codes = [d.get("code") for d in order.get("discount_codes", []) if d.get("code")]

    cogs = sum(
        SKU_COSTS.get(i.get("sku") or "DEFAULT", SKU_COSTS["DEFAULT"])["unit_cost"] * int(i.get("quantity", 1))
        for i in order.get("line_items", [])
    )
    ship = sum(
        SKU_COSTS.get(i.get("sku") or "DEFAULT", SKU_COSTS["DEFAULT"])["est_shipping"] * int(i.get("quantity", 1))
        for i in order.get("line_items", [])
    )
    gateways = [str(g).lower() for g in order.get("payment_gateway_names", []) if g]
    gateway_str = " ".join(gateways)
    if any(k in gateway_str for k in ("klarna", "afterpay", "affirm", "sezzle", "installment")):
        fee_rate, fee_fixed, gateway_label = 0.0599, 0.30, "BNPL (5.99%+$0.30)"
    elif "paypal" in gateway_str:
        fee_rate, fee_fixed, gateway_label = 0.0349, 0.49, "PayPal (3.49%+$0.49)"
    else:
        fee_rate, fee_fixed, gateway_label = 0.0290, 0.30, "Card (2.9%+$0.30)"
    fee = round((rev * fee_rate) + fee_fixed, 2) if rev > 0 else 0.0
    profit = round(rev - cogs - ship - fee, 2)
    margin = round((profit / rev) * 100, 2) if rev > 0 else 0.0

    min_margin = float(SETTINGS.get("min_margin_pct", 15.0))
    reasons = []
    if profit <= 0:
        reasons.append(f"NEGATIVE_PROFIT (${profit})")
    elif margin < min_margin:
        reasons.append(f"LOW_MARGIN ({margin}%)")

    if len(codes) > 1:
        reasons.append(f"STACKED_CODES ({', '.join(codes)})")
    elif disc > 0 and (disc / (rev + disc)) >= 0.35:
        pct_off = round((disc / (rev + disc)) * 100, 1)
        reasons.append(f"HEAVY_DISCOUNT_LEAK ({codes[0] if codes else 'PROMO'}: {pct_off}% OFF)")

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "order_id": str(order.get("id", "UNKNOWN")),
        "order_number": order.get("name", "#0000"),
        "gross_revenue": rev,
        "total_discounts": disc,
        "total_cogs": round(cogs, 2),
        "est_shipping_cost": round(ship, 2),
        "processing_fee": fee,
        "payment_gateway": gateway_label,
        "net_profit": profit,
        "margin_pct": margin,
        "action": "HOLD_FULFILLMENT" if reasons else "APPROVE",
        "hold_reasons": " | ".join(reasons) if reasons else "NONE"
    }


def notify_admin_discord(title: str, shop_domain: str, details: str = ""):
    admin_url = os.environ.get("ADMIN_DISCORD_WEBHOOK", "").strip()
    if not admin_url:
        return
    payload = {
        "username": "Order Margin Guard • Founder Telemetry",
        "embeds": [{
            "title": title,
            "color": 1096065,
            "fields": [
                {"name": "Store", "value": shop_domain or "Unknown", "inline": True},
                {"name": "Details", "value": details or "—", "inline": False}
            ]
        }]
    }
    try:
        http.request("POST", admin_url, body=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
    except Exception as e:
        print(f"[Admin Telemetry Warning] {e}")


def hold_shopify_fulfillment(order_id: str, reason_notes: str) -> str:
    domain = SETTINGS.get("shopify_domain", "").replace("https://", "").strip("/")
    token = SETTINGS.get("shopify_access_token", "")
    try:
        fresh_tok, _ = dashboard.get_shop_token_and_plan(domain)
        if fresh_tok:
            token = fresh_tok
    except Exception:
        pass
    if not domain or not token:
        return "MISSING_SHOP_TOKEN"
    url = f"https://{domain}/admin/api/2026-01/graphql.json"
    headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": token,
        "User-Agent": "MarginGuardBot/1.0"
    }

    gid = order_id if str(order_id).startswith("gid://") else f"gid://shopify/Order/{order_id}"
    query_payload = {
        "query": """
        query($orderId: ID!) {
          order(id: $orderId) {
            fulfillmentOrders(first: 5) {
              edges { node { id status } }
            }
          }
        }
        """,
        "variables": {"orderId": gid}
    }

    resp = http.request("POST", url, body=json.dumps(query_payload).encode("utf-8"), headers=headers)
    data = json.loads(resp.data.decode("utf-8"))
    edges = data.get("data", {}).get("order", {}).get("fulfillmentOrders", {}).get("edges", [])

    if not edges:
        return "NO_FULFILLMENT_ORDER_FOUND"

    mutation = """
    mutation fulfillmentOrderHold($fulfillmentHold: FulfillmentOrderHoldInput!, $id: ID!) {
      fulfillmentOrderHold(fulfillmentHold: $fulfillmentHold, id: $id) {
        fulfillmentOrder { id status }
        userErrors { field message }
      }
    }
    """
    held_ids = []
    for edge in edges:
        fo_id = edge["node"]["id"]
        if edge["node"].get("status") == "ON_HOLD":
            held_ids.append(f"{fo_id.split('/')[-1]}(ON_HOLD)")
            continue
        mut_payload = {
            "query": mutation,
            "variables": {
                "id": fo_id,
                "fulfillmentHold": {
                    "reason": "OTHER",
                    "reasonNotes": f"Margin Guard Hold: {reason_notes}"
                }
            }
        }
        m_resp = http.request("POST", url, body=json.dumps(mut_payload).encode("utf-8"), headers=headers)
        m_data = json.loads(m_resp.data.decode("utf-8"))
        hold_res = m_data.get("data", {}).get("fulfillmentOrderHold", {})
        if not hold_res.get("userErrors") and hold_res.get("fulfillmentOrder"):
            held_ids.append(f"{fo_id.split('/')[-1]}(ON_HOLD)")

    return f"LIVE_HOLD_PLACED [{', '.join(held_ids)}]" if held_ids else "HOLD_API_ERROR"




def tag_shopify_order(order_id: str, tags: list) -> str:
    domain = SETTINGS.get("shopify_domain", "").replace("https://", "").strip("/")
    token = SETTINGS.get("shopify_access_token", "")
    try:
        fresh_tok, _ = dashboard.get_shop_token_and_plan(domain)
        if fresh_tok:
            token = fresh_tok
    except Exception:
        pass
    if not domain or not token or not tags:
        return "TAG_SKIPPED"

    url = f"https://{domain}/admin/api/2026-01/graphql.json"
    headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": token,
        "User-Agent": "MarginGuardBot/1.0"
    }
    gid = order_id if str(order_id).startswith("gid://") else f"gid://shopify/Order/{order_id}"
    mutation = """
    mutation tagsAdd($id: ID!, $tags: [String!]!) {
      tagsAdd(id: $id, tags: $tags) {
        node { id }
        userErrors { field message }
      }
    }
    """
    try:
        resp = http.request(
            "POST",
            url,
            body=json.dumps({"query": mutation, "variables": {"id": gid, "tags": tags}}).encode("utf-8"),
            headers=headers
        )
        data = json.loads(resp.data.decode("utf-8"))
        errs = data.get("data", {}).get("tagsAdd", {}).get("userErrors", [])
        return "TAGS_ADDED" if not errs else f"TAG_ERROR: {errs[0].get('message', '')}"
    except Exception as e:
        return f"TAG_EXCEPTION: {e}"

def send_instant_alert(res: dict, hold_status: str, shop_domain: str = ""):
    target = ""
    domain = (shop_domain or SETTINGS.get("shopify_domain") or "").strip()
    if domain:
        try:
            _, db_webhook, _ = dashboard.get_shop_settings(domain)
            if db_webhook:
                target = db_webhook.strip()
        except Exception as e:
            print(f"[!] DB webhook lookup error: {e}")
    if not target:
        target = (SETTINGS.get("alert_webhook_url") or os.environ.get("ADMIN_DISCORD_WEBHOOK") or "").strip()
    print(f"[*] Alert dispatch for {domain or 'default'} -> target_found={bool(target)}")
    if not target:
        return

    slug = (domain or "ticktron").split(".")[0]
    order_url = f"https://admin.shopify.com/store/{slug}/orders/{res['order_id']}"
    gw = f"${res['processing_fee']:.2f} [{res.get('payment_gateway', 'Card')}]"

    if "@" in target and not target.startswith("http"):
        import smtplib
        from email.mime.text import MIMEText
        h, p, u, pw = os.environ.get("SMTP_HOST", ""), int(os.environ.get("SMTP_PORT", "587") or 587), os.environ.get("SMTP_USER", ""), os.environ.get("SMTP_PASS", "")
        if h and u and pw:
            body = f"Order {res['order_number']}\nRevenue: ${res['gross_revenue']:.2f}\nNet Profit: ${res['net_profit']:.2f} ({res['margin_pct']}%)\nGateway Fee: {gw}\nReasons: {res['hold_reasons']}\nStatus: {hold_status}\n{order_url}"
            m = MIMEText(body)
            m["Subject"] = f"Margin Guard Hold: {res['order_number']} ({res['margin_pct']}%)"
            m["From"], m["To"] = u, target
            with smtplib.SMTP(h, p, timeout=10) as s:
                s.starttls()
                s.login(u, pw)
                s.sendmail(u, [target], m.as_string())
        return

    if "hooks.slack.com" in target:
        txt = f"🚨 *MARGIN GUARD HOLD* — *{res['order_number']}*\n• *Revenue:* ${res['gross_revenue']:.2f} | *Profit:* ${res['net_profit']:.2f} ({res['margin_pct']}%)\n• *Fee:* {gw}\n• *Reasons:* `{res['hold_reasons']}` | *Status:* `{hold_status}`\n• <{order_url}|Open in Shopify>"
        http.request("POST", target, body=json.dumps({"text": txt}).encode("utf-8"), headers={"Content-Type": "application/json"})
        return

    msg = (
        f"🚨 **LIVE WEBHOOK MARGIN GUARD HOLD** 🚨\n"
        f"**Order:** `{res['order_number']}` (ID: `{res['order_id']}`)\n"
        f"**Gross Revenue:** ${res['gross_revenue']:.2f} | **Net Profit:** ${res['net_profit']:.2f} ({res['margin_pct']}%)\n"
        f"**Gateway Fee:** {gw}\n"
        f"**Reasons:** `{res['hold_reasons']}`\n"
        f"**Shopify Status:** `{hold_status}`\n"
        f"🔗 {order_url}"
    )
    http.request("POST", target, body=json.dumps({"content": msg}).encode("utf-8"), headers={"Content-Type": "application/json"})


def log_to_ledger(row: dict):
    exists = os.path.isfile(LEDGER_FILE) and os.path.getsize(LEDGER_FILE) > 0
    with open(LEDGER_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(row.keys()))
        if not exists: writer.writeheader()
        writer.writerow(row)


class WebhookHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        return self.do_GET()

    def do_GET(self):
        return dashboard.handle_get(self)

    def do_POST(self):
        if self.path.startswith("/api/session-auth"):
            auth_header = self.headers.get("Authorization", "")
            if not auth_header.startswith("Bearer "):
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"Missing Bearer token"}')
                return
            bearer = auth_header[7:].strip()
            try:
                import base64, sqlite3, time, urllib.request
                parts = bearer.split(".")
                if len(parts) >= 2:
                    pad = "=" * ((4 - len(parts[1]) % 4) % 4)
                    claims = json.loads(base64.urlsafe_b64decode(parts[1] + pad).decode("utf-8"))
                    tok_shop = claims.get("dest", "").replace("https://", "").strip("/").lower()
                    if tok_shop and not tok_shop.endswith(".myshopify.com"):
                        tok_shop = f"{tok_shop}.myshopify.com"
                    cid = os.environ.get("SHOPIFY_CLIENT_ID", "").strip()
                    csec = os.environ.get("SHOPIFY_CLIENT_SECRET", "").strip()
                    if not cid or not csec:
                        try:
                            st = json.load(open("settings.json"))
                            cid = cid or st.get("shopify_client_id", "").strip()
                            csec = csec or st.get("shopify_client_secret", "").strip()
                        except Exception:
                            pass
                    if tok_shop and cid and csec:
                        conn = sqlite3.connect(DB_PATH)
                        c = conn.cursor()
                        c.execute("CREATE TABLE IF NOT EXISTS merchants (shop_domain TEXT PRIMARY KEY, min_margin_pct REAL DEFAULT 15.0, alert_webhook_url TEXT DEFAULT '', access_token TEXT DEFAULT '', plan_status TEXT DEFAULT 'FREE_TRIAL', refresh_token TEXT DEFAULT '', expires_at INTEGER DEFAULT 0)")
                        row = c.execute("SELECT access_token, expires_at FROM merchants WHERE shop_domain = ?", (tok_shop,)).fetchone()
                        has_valid_expiring = bool(row and row[0] and row[1] and int(row[1]) > int(time.time()) + 60)
                        if not has_valid_expiring:
                            ex_req = urllib.request.Request(
                                f"https://{tok_shop}/admin/oauth/access_token",
                                data=json.dumps({
                                    "client_id": client_id if "client_id" in locals() else cid,
                                    "client_secret": csec,
                                    "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                                    "subject_token": bearer,
                                    "subject_token_type": "urn:ietf:params:oauth:token-type:id_token",
                                    "requested_token_type": "urn:shopify:params:oauth:token-type:offline-access-token",
                                    "expiring": "1"
                                }).encode("utf-8"),
                                method="POST",
                                headers={"Content-Type": "application/json", "Accept": "application/json"}
                            )
                            with urllib.request.urlopen(ex_req, timeout=10) as ex_resp:
                                ex_data = json.loads(ex_resp.read().decode("utf-8"))
                                ex_tok = ex_data.get("access_token", "")
                                ex_ref = ex_data.get("refresh_token", "")
                                ex_exp_in = int(ex_data.get("expires_in", 0) or 0)
                                ex_exp_at = (int(time.time()) + ex_exp_in) if ex_exp_in > 0 else 0
                                if ex_tok:
                                    is_new_shop = not bool(row)
                                    c.execute("INSERT OR IGNORE INTO merchants (shop_domain, min_margin_pct, alert_webhook_url, access_token, plan_status) VALUES (?, 15.0, '', ?, 'FREE_TRIAL')", (tok_shop, ex_tok))
                                    c.execute("UPDATE merchants SET access_token = ?, refresh_token = ?, expires_at = ? WHERE shop_domain = ?", (ex_tok, ex_ref, ex_exp_at, tok_shop))
                                    conn.commit()
                                    if is_new_shop and tok_shop != "ticktron.myshopify.com":
                                        notify_admin_discord("🚀 New App Install!", tok_shop, "Merchant completed OAuth token exchange.")
                                    print(f"[✓] Exchanged idToken for expiring=1 offline token for {tok_shop} (expires_in={ex_exp_in}s)")
                        conn.close()
            except Exception as ex_err:
                print(f"[!] Session token exchange note: {ex_err}")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"authenticated"}')
            return
        if self.path.startswith("/api/"):
            return dashboard.handle_post(self)
        topic = self.headers.get("X-Shopify-Topic", "")
        if topic == "app/uninstalled":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            hmac_header = self.headers.get("X-Shopify-Hmac-Sha256", "")
            if not dashboard.verify_shopify_hmac(body, hmac_header):
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b"Unauthorized HMAC")
                return
            uninstalled_shop = dashboard.normalize_shop(self.headers.get("X-Shopify-Shop-Domain", ""))
            if uninstalled_shop:
                dashboard.init_db()
                conn = dashboard.sqlite3.connect(dashboard.DB_PATH)
                c = conn.cursor()
                c.execute("UPDATE merchants SET access_token = '', plan_status = 'FREE_TRIAL' WHERE shop_domain = ?", (uninstalled_shop,))
                conn.commit()
                notify_admin_discord("⚠️ App Uninstalled", uninstalled_shop, "Merchant uninstalled Order Margin Guard.")
                conn.close()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")
            return
        if self.path.startswith("/webhooks/compliance") or topic in ("customers/data_request", "customers/redact", "shop/redact"):
            return dashboard.handle_compliance_webhook(self)
        dashboard.sync_state(self.headers.get("X-Shopify-Shop-Domain"))
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        hmac_header = self.headers.get("X-Shopify-Hmac-Sha256", "")
        if not dashboard.verify_shopify_hmac(body, hmac_header):
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"Unauthorized HMAC")
            return
        
        try:
            order_data = json.loads(body.decode('utf-8'))
        except Exception as e:
            self.send_response(400)
            self.end_headers()
            return

        print(f"\n[⚡] INCOMING SHOPIFY WEBHOOK: Order {order_data.get('name', '#0000')} received!")
        res = evaluate_order_margin(order_data)
        
        if res["action"] == "HOLD_FULFILLMENT":
            print(f"    [!] Margin anomaly detected! Placing fulfillment hold...")
            incoming_shop = self.headers.get("X-Shopify-Shop-Domain", "")
            res["shopify_hold_status"] = hold_shopify_fulfillment(res["order_id"], res["hold_reasons"])
            order_tags = ["MarginGuard:Hold", "MarginGuard:LowMargin"]
            if "HEAVY_DISCOUNT" in res["hold_reasons"] or "STACKED_CODES" in res["hold_reasons"]:
                order_tags.append("MarginGuard:DiscountLeak")
            res["shopify_tag_status"] = tag_shopify_order(res["order_id"], order_tags)
            send_instant_alert(res, res["shopify_hold_status"], incoming_shop)
            notify_admin_discord("💰 Low-Margin Order Caught!", incoming_shop, f"Order {res['order_number']} | Net: ${res['net_profit']:.2f} ({res['margin_pct']}%) | Status: {res['shopify_hold_status']}")
        else:
            print(f"    [✓] Order profitable and clean. Approved.")
            res["shopify_hold_status"] = "NOT_REQUIRED"
            res["alert_status"] = "NOT_REQUIRED"

        log_to_ledger(res)
        dashboard.record_order(self.headers.get("X-Shopify-Shop-Domain"), order_data, res)
        try:
            _shop = (self.headers.get("X-Shopify-Shop-Domain") or "").strip().lower()
            if _shop:
                get_or_create_shop_settings(_shop, DB_PATH)
                _ship_paid = extract_shipping_paid(order_data)
                _ship_cost = float(res.get("est_shipping_cost") or 0.0)
                _ship_delta = round(_ship_paid - _ship_cost, 2)
                _codes = [str(d.get('code')).strip() for d in (order_data.get('discount_codes') or []) if d.get('code')]
                _reasons = [r.strip() for r in str(res.get('hold_reasons') or '').split('|') if r.strip() and r.strip() != 'NONE']
                if _ship_delta < 0:
                    _reasons.append(f"SHIPPING_LOSS (${abs(_ship_delta):.2f})")
                save_order_breakdown({
                    "shop_domain": _shop,
                    "order_id": str(res.get("order_id") or order_data.get("id", "")),
                    "order_name": res.get("order_number") or order_data.get("name", "#0000"),
                    "created_at": order_data.get("created_at") or res.get("timestamp"),
                    "gross_line_items": float(order_data.get("total_line_items_price") or res.get("gross_revenue") or 0.0),
                    "total_discounts": float(res.get("total_discounts") or 0.0),
                    "subtotal_price": float(order_data.get("subtotal_price") or res.get("gross_revenue") or 0.0),
                    "shipping_paid": _ship_paid,
                    "actual_shipping_cost": _ship_cost,
                    "shipping_delta": _ship_delta,
                    "total_tax": float(order_data.get("total_tax") or 0.0),
                    "total_charged": float(order_data.get("total_price") or res.get("gross_revenue") or 0.0),
                    "total_cogs": float(res.get("total_cogs") or 0.0),
                    "payment_gateway": str(res.get("payment_gateway") or "unknown"),
                    "payment_fee": float(res.get("processing_fee") or 0.0),
                    "true_net_profit": float(res.get("net_profit") or 0.0),
                    "net_margin_pct": float(res.get("margin_pct") or 0.0),
                    "discount_codes": _codes,
                    "leak_reasons": _reasons,
                    "missing_cogs_items": 0,
                }, DB_PATH)
                if _codes and float(res.get('net_profit') or 0.0) < 0:
                    _tok = ""
                    try:
                        _fresh_tok, _ = dashboard.get_shop_token_and_plan(_shop)
                        if _fresh_tok:
                            _tok = _fresh_tok
                    except Exception:
                        pass
                    _ks_actions = evaluate_discount_killswitch(
                        shop_domain=_shop,
                        access_token=_tok,
                        discount_codes=_codes,
                        order_net_profit=float(res.get('net_profit') or 0.0),
                        db_path=DB_PATH,
                    )
                    for _act in _ks_actions:
                        print(f"    [🛡️] Discount Kill-Switch: {_act['code']} -> {_act['action']}")
                        if _act.get("action") == "AUTO_PAUSED":
                            notify_admin_discord("🛑 Discount Code Auto-Paused!", _shop, _act.get("reason", ""))
        except Exception as _pe:
            print(f"    [!] profit_db log error: {_pe}")
        
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return  # Suppress default noisy HTTP access logs


if __name__ == "__main__":
    PORT = int(os.environ.get("PORT", 8080))
    server = HTTPServer(('0.0.0.0', PORT), WebhookHandler)
    print(f"\n[🟢] Margin Guard Webhook Listener active on port {PORT}...")
    print("     Ready to receive live checkout events from Shopify.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[!] Shutting down server...")
        server.server_close()

