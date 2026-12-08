import json
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from profit_db import (
    DEFAULT_DB_PATH,
    get_or_create_shop_settings,
    get_recent_discount_losses,
    log_guardrail_event,
)

SHOPIFY_API_VERSION = "2026-01"


def _shopify_graphql(
    shop_domain: str,
    access_token: str,
    query: str,
    variables: Dict[str, Any],
) -> Dict[str, Any]:
    domain = shop_domain.replace("https://", "").replace("http://", "").strip("/")
    url = f"https://{domain}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
    payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Shopify-Access-Token": access_token,
            "User-Agent": "MarginGuardBot/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return {"http_error": e.code, "body": body}
    except Exception as e:
        return {"error": str(e)}


def lookup_discount_code_node(
    shop_domain: str, access_token: str, code: str
) -> Dict[str, Any]:
    """Find a Shopify DiscountCodeNode GID and current status by code string."""
    query = """
    query($code: String!) {
      codeDiscountNodeByCode(code: $code) {
        id
        codeDiscount {
          __typename
          ... on DiscountCodeBasic { title status }
          ... on DiscountCodeBxgy { title status }
          ... on DiscountCodeFreeShipping { title status }
          ... on DiscountCodeApp { title status }
        }
      }
    }
    """
    resp = _shopify_graphql(shop_domain, access_token, query, {"code": code})
    if "http_error" in resp or "error" in resp:
        return {"ok": False, "status": "API_ERROR", "raw": resp}

    if resp.get("errors"):
        msg = str(resp["errors"])
        if "ACCESS_DENIED" in msg.upper() or "read_discounts" in msg:
            return {"ok": False, "status": "MISSING_DISCOUNT_SCOPE", "raw": resp}
        return {"ok": False, "status": "GRAPHQL_ERROR", "raw": resp}

    node = (resp.get("data") or {}).get("codeDiscountNodeByCode")
    if not node:
        return {"ok": False, "status": "NOT_FOUND"}

    discount_info = node.get("codeDiscount") or {}
    return {
        "ok": True,
        "id": node.get("id"),
        "title": discount_info.get("title") or code,
        "discount_status": discount_info.get("status") or "UNKNOWN",
        "typename": discount_info.get("__typename") or "Unknown",
    }


def deactivate_discount_code(
    shop_domain: str, access_token: str, discount_node_id: str
) -> Dict[str, Any]:
    """Pause an active Shopify code discount without deleting it."""
    mutation = """
    mutation($id: ID!) {
      discountCodeDeactivate(id: $id) {
        codeDiscountNode {
          id
        }
        userErrors {
          field
          code
          message
        }
      }
    }
    """
    resp = _shopify_graphql(
        shop_domain, access_token, mutation, {"id": discount_node_id}
    )
    if "http_error" in resp or "error" in resp:
        return {"ok": False, "status": "API_ERROR", "raw": resp}

    if resp.get("errors"):
        msg = str(resp["errors"])
        if "ACCESS_DENIED" in msg.upper() or "write_discounts" in msg:
            return {"ok": False, "status": "MISSING_DISCOUNT_SCOPE", "raw": resp}
        return {"ok": False, "status": "GRAPHQL_ERROR", "raw": resp}

    payload = (resp.get("data") or {}).get("discountCodeDeactivate") or {}
    user_errors = payload.get("userErrors") or []
    if user_errors:
        return {"ok": False, "status": "USER_ERROR", "errors": user_errors}

    return {"ok": True, "status": "DEACTIVATED", "node": payload.get("codeDiscountNode")}


def evaluate_discount_killswitch(
    shop_domain: str,
    access_token: Optional[str],
    discount_codes: List[str],
    order_net_profit: float,
    db_path: str = DEFAULT_DB_PATH,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    """
    Evaluate all discount codes on a losing order against the shop's 24h loss limits.
    Returns a list of guardrail action results.
    """
    if order_net_profit >= 0 or not discount_codes:
        return []

    settings = get_or_create_shop_settings(shop_domain, db_path)
    max_neg_orders = int(settings.get("discount_neg_order_limit") or 3)
    max_loss_usd = float(settings.get("discount_loss_threshold_usd") or 150.0)
    auto_pause_enabled = bool(settings.get("auto_pause_discounts"))

    actions: List[Dict[str, Any]] = []
    seen = set()

    for raw_code in discount_codes:
        code = str(raw_code).strip().upper()
        if not code or code in seen:
            continue
        seen.add(code)

        stats = get_recent_discount_losses(shop_domain, code, hours=24, db_path=db_path)
        neg_orders = stats["negative_orders"]
        total_loss = stats["total_loss_usd"]

        tripped = (neg_orders >= max_neg_orders) or (total_loss >= max_loss_usd)
        if not tripped:
            continue

        reason = (
            f"Code {code} caused {neg_orders} negative-margin order(s) "
            f"totaling ${total_loss:.2f} in losses over the last 24h "
            f"(limits: {max_neg_orders} orders or ${max_loss_usd:.2f})."
        )

        # Estimate prevented loss as 2x the current 24h bleed if left unpaused
        est_prevented = round(total_loss * 2.0, 2)

        if not auto_pause_enabled:
            log_guardrail_event(
                shop_domain=shop_domain,
                event_type="DISCOUNT_KILLSWITCH_RECOMMENDED",
                target_id=code,
                target_label=code,
                reason=reason,
                estimated_loss_prevented=est_prevented,
                db_path=db_path,
            )
            actions.append(
                {
                    "code": code,
                    "action": "RECOMMENDED_UPGRADE",
                    "reason": reason,
                    "stats": stats,
                }
            )
            continue

        if dry_run:
            log_guardrail_event(
                shop_domain=shop_domain,
                event_type="DISCOUNT_AUTO_PAUSED_DRY_RUN",
                target_id=f"dry-run:{code}",
                target_label=code,
                reason=reason,
                estimated_loss_prevented=est_prevented,
                db_path=db_path,
            )
            actions.append(
                {
                    "code": code,
                    "action": "PAUSED_DRY_RUN",
                    "reason": reason,
                    "stats": stats,
                }
            )
            continue

        if not access_token:
            actions.append(
                {
                    "code": code,
                    "action": "SKIPPED_NO_TOKEN",
                    "reason": reason,
                    "stats": stats,
                }
            )
            continue

        lookup = lookup_discount_code_node(shop_domain, access_token, code)
        if not lookup.get("ok"):
            actions.append(
                {
                    "code": code,
                    "action": lookup.get("status", "LOOKUP_FAILED"),
                    "reason": reason,
                    "stats": stats,
                }
            )
            continue

        if lookup.get("discount_status") == "EXPIRED":
            actions.append(
                {
                    "code": code,
                    "action": "ALREADY_PAUSED",
                    "target_id": lookup["id"],
                    "reason": reason,
                    "stats": stats,
                }
            )
            continue

        deact = deactivate_discount_code(shop_domain, access_token, lookup["id"])
        if deact.get("ok"):
            log_guardrail_event(
                shop_domain=shop_domain,
                event_type="DISCOUNT_AUTO_PAUSED",
                target_id=lookup["id"],
                target_label=code,
                reason=reason,
                estimated_loss_prevented=est_prevented,
                db_path=db_path,
            )
            actions.append(
                {
                    "code": code,
                    "action": "AUTO_PAUSED",
                    "target_id": lookup["id"],
                    "reason": reason,
                    "estimated_loss_prevented": est_prevented,
                    "stats": stats,
                }
            )
        else:
            actions.append(
                {
                    "code": code,
                    "action": deact.get("status", "DEACTIVATE_FAILED"),
                    "target_id": lookup["id"],
                    "reason": reason,
                    "stats": stats,
                }
            )

    return actions


if __name__ == "__main__":
    from datetime import datetime
    from profit_db import get_conn, init_profit_tables, save_order_breakdown

    test_db = "test_killswitch.db"
    shop = "demo-store.myshopify.com"
    init_profit_tables(test_db)
    get_or_create_shop_settings(shop, test_db)

    # Simulate 3 losing orders with code VIP30 in the last 24h
    now_iso = datetime.utcnow().isoformat()
    for i in range(1, 4):
        save_order_breakdown(
            {
                "shop_domain": shop,
                "order_id": f"8800{i}",
                "order_name": f"#200{i}",
                "created_at": now_iso,
                "gross_line_items": 50.0,
                "total_discounts": 25.0,
                "subtotal_price": 25.0,
                "shipping_paid": 0.0,
                "actual_shipping_cost": 7.0,
                "shipping_delta": -7.0,
                "total_tax": 0.0,
                "total_charged": 25.0,
                "total_cogs": 22.0,
                "payment_gateway": "shopify_payments",
                "payment_fee": 1.03,
                "true_net_profit": -5.03,
                "net_margin_pct": -20.12,
                "discount_codes": ["VIP30"],
                "leak_reasons": ["NEGATIVE_NET_PROFIT"],
                "missing_cogs_items": 0,
            },
            test_db,
        )

    print("1) Starter/Growth (auto_pause OFF):")
    print(evaluate_discount_killswitch(shop, None, ["VIP30"], -5.03, db_path=test_db))

    # Enable Pro auto-pause and test dry run
    with get_conn(test_db) as conn:
        conn.execute(
            "UPDATE shop_settings SET plan_tier = 'pro', auto_pause_discounts = 1 WHERE shop_domain = ?",
            (shop,),
        )

    print("\n2) Pro Tier (auto_pause ON, dry_run=True):")
    print(
        evaluate_discount_killswitch(
            shop, "fake-token", ["VIP30"], -5.03, db_path=test_db, dry_run=True
        )
    )
