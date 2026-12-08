import html
import json
from datetime import datetime, timedelta
from typing import Any, Dict, List, Tuple

from profit_db import (
    DEFAULT_DB_PATH,
    get_conn,
    get_or_create_shop_settings,
    init_profit_tables,
    save_order_breakdown,
)
from profit_engine import extract_shipping_paid

DEV_TEST_SHOPS = {"ticktron.myshopify.com"}


def resolve_plan_tier(plan_status: str) -> str:
    """Map Shopify Managed Pricing status string to free | starter | growth | pro."""
    raw = (plan_status or "").strip()
    lower = raw.lower()
    if not raw or "free" in lower:
        return "free"

    inner = ""
    if "(" in raw and ")" in raw:
        inner = raw.split("(", 1)[1].rsplit(")", 1)[0].strip().lower()
    check_str = inner or lower

    if any(k in check_str for k in ("scale", "pro", "149", "299")):
        return "pro"
    if any(k in check_str for k in ("growth", "79")):
        return "growth"
    if "pro_active" in lower or any(k in check_str for k in ("starter", "19", "29", "9.99")):
        return "starter"
    return "free"


def is_pro_unlocked(shop_domain: str, tier: str) -> bool:
    return tier != "free" or shop_domain.strip().lower() in DEV_TEST_SHOPS


def sync_plan_tier_to_settings(
    shop_domain: str, plan_status: str, db_path: str = DEFAULT_DB_PATH
) -> Dict[str, Any]:
    """Ensure shop_settings exists and reflects the merchant's current tier."""
    init_profit_tables(db_path)
    settings = get_or_create_shop_settings(shop_domain, db_path)
    tier = resolve_plan_tier(plan_status)
    effective_tier = "pro" if is_pro_unlocked(shop_domain, tier) else tier

    auto_pause = int(settings.get("auto_pause_discounts") or 0)
    if effective_tier != "pro":
        auto_pause = 0

    if settings.get("plan_tier") != effective_tier or int(settings.get("auto_pause_discounts") or 0) != auto_pause:
        with get_conn(db_path) as conn:
            conn.execute(
                """
                UPDATE shop_settings
                SET plan_tier = ?, auto_pause_discounts = ?, updated_at = ?
                WHERE shop_domain = ?
                """,
                (effective_tier, auto_pause, datetime.utcnow().isoformat(), shop_domain),
            )
        settings["plan_tier"] = effective_tier
        settings["auto_pause_discounts"] = auto_pause

    return settings


def save_guardrail_settings(
    shop_domain: str,
    form: Dict[str, str],
    plan_status: str,
    db_path: str = DEFAULT_DB_PATH,
) -> None:
    """Save Discount Kill-Switch and shipping defaults from /api/guardrails."""
    init_profit_tables(db_path)
    get_or_create_shop_settings(shop_domain, db_path)
    tier = resolve_plan_tier(plan_status)
    can_auto_pause = is_pro_unlocked(shop_domain, tier)

    want_auto = str(form.get("auto_pause_discounts", "")).lower() in ("1", "on", "true", "yes")
    auto_pause_val = 1 if (want_auto and can_auto_pause) else 0

    try:
        neg_limit = max(1, int(form.get("discount_neg_order_limit", 3)))
    except ValueError:
        neg_limit = 3
    try:
        loss_limit = max(1.0, float(form.get("discount_loss_threshold_usd", 150.0)))
    except ValueError:
        loss_limit = 150.0
    try:
        default_ship = max(0.0, float(form.get("default_shipping_cost", 6.50)))
    except ValueError:
        default_ship = 6.50

    with get_conn(db_path) as conn:
        conn.execute(
            """
            UPDATE shop_settings
            SET auto_pause_discounts = ?,
                discount_neg_order_limit = ?,
                discount_loss_threshold_usd = ?,
                default_shipping_cost = ?,
                updated_at = ?
            WHERE shop_domain = ?
            """,
            (
                auto_pause_val,
                neg_limit,
                round(loss_limit, 2),
                round(default_ship, 2),
                datetime.utcnow().isoformat(),
                shop_domain,
            ),
        )


def _fetch_7d_metrics(shop_domain: str, db_path: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
    cutoff = (datetime.utcnow() - timedelta(days=7)).isoformat()
    window_label = "Last 7 Days"
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT order_name, true_net_profit, shipping_delta, payment_fee,
                   total_discounts, discount_codes_json, leak_reasons_json
            FROM order_profit_breakdowns
            WHERE shop_domain = ? AND created_at >= ?
            ORDER BY id DESC
            """,
            (shop_domain, cutoff),
        ).fetchall()
        if not rows:
            window_label = "All Synced Orders"
            rows = conn.execute(
                """
                SELECT order_name, true_net_profit, shipping_delta, payment_fee,
                       total_discounts, discount_codes_json, leak_reasons_json
                FROM order_profit_breakdowns
                WHERE shop_domain = ?
                ORDER BY id DESC
                LIMIT 100
                """,
                (shop_domain,),
            ).fetchall()

        events = conn.execute(
            """
            SELECT event_type, target_label, reason, estimated_loss_prevented, created_at
            FROM guardrail_events
            WHERE shop_domain = ?
            ORDER BY id DESC
            LIMIT 8
            """,
            (shop_domain,),
        ).fetchall()

    total_orders = len(rows)
    total_net = round(sum(float(r["true_net_profit"] or 0.0) for r in rows), 2)
    total_ship_loss = round(
        sum(abs(float(r["shipping_delta"] or 0.0)) for r in rows if float(r["shipping_delta"] or 0.0) < 0),
        2,
    )
    total_fees = round(sum(float(r["payment_fee"] or 0.0) for r in rows), 2)
    losing_orders = sum(1 for r in rows if float(r["true_net_profit"] or 0.0) < 0)

    code_stats: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        net = float(r["true_net_profit"] or 0.0)
        disc = float(r["total_discounts"] or 0.0)
        for c in json.loads(r["discount_codes_json"] or "[]"):
            cu = str(c).strip().upper()
            if not cu:
                continue
            entry = code_stats.setdefault(cu, {"code": cu, "uses": 0, "losing_orders": 0, "total_loss": 0.0, "total_discounts": 0.0})
            entry["uses"] += 1
            entry["total_discounts"] = round(entry["total_discounts"] + disc, 2)
            if net < 0:
                entry["losing_orders"] += 1
                entry["total_loss"] = round(entry["total_loss"] + abs(net), 2)

    leaking_codes = sorted(code_stats.values(), key=lambda x: (x["total_loss"], x["total_discounts"]), reverse=True)[:5]
    summary = {
        "window_label": window_label,
        "total_orders": total_orders,
        "losing_orders": losing_orders,
        "total_net": total_net,
        "total_ship_loss": total_ship_loss,
        "total_fees": total_fees,
    }
    return summary, leaking_codes, [dict(e) for e in events]


def render_profit_suite_cards(
    shop_domain: str, plan_status: str, db_path: str = DEFAULT_DB_PATH
) -> str:
    """Render the Profit-Leak Intelligence & Discount Kill-Switch HTML cards."""
    settings = sync_plan_tier_to_settings(shop_domain, plan_status, db_path)
    tier = settings.get("plan_tier", "free")
    pro_ready = is_pro_unlocked(shop_domain, tier)
    growth_ready = pro_ready or tier == "growth"

    summary, leaking_codes, events = _fetch_7d_metrics(shop_domain, db_path)
    store_handle = shop_domain.replace(".myshopify.com", "")
    pricing_url = f"https://admin.shopify.com/store/{html.escape(store_handle)}/charges/Margin-guard-25/pricing_plans"
    safe_shop = html.escape(shop_domain)

    net_color = "#34d399" if summary["total_net"] >= 0 else "#f87171"
    tier_badge = f"<span class='badge-ok'>{html.escape(tier.upper())} SUITE</span>"

    # Leaking discount codes table
    if leaking_codes:
        code_rows = ""
        for item in leaking_codes:
            badge = (
                f"<span class='badge-hold'>-${item['total_loss']:.2f} loss</span>"
                if item["total_loss"] > 0
                else "<span class='badge-ok'>Profitable</span>"
            )
            code_rows += (
                f"<tr><td><strong>{html.escape(item['code'])}</strong></td>"
                f"<td>{item['uses']}</td>"
                f"<td>{item['losing_orders']}</td>"
                f"<td>${item['total_discounts']:.2f}</td>"
                f"<td>{badge}</td></tr>"
            )
    else:
        code_rows = "<tr><td colspan='5' style='color:#94a3b8;text-align:center'>No discount code leaks recorded in this window.</td></tr>"

    # Guardrail activity log
    if events:
        event_rows = ""
        for ev in events:
            etype = html.escape(str(ev.get("event_type", "")))
            badge_cls = "badge-ok" if "AUTO_PAUSED" in etype else "badge-hold"
            label = html.escape(str(ev.get("target_label") or "-"))
            reason = html.escape(str(ev.get("reason") or ""))
            saved = float(ev.get("estimated_loss_prevented") or 0.0)
            event_rows += (
                f"<tr><td><span class='{badge_cls}'>{etype}</span></td>"
                f"<td><strong>{label}</strong></td>"
                f"<td style='font-size:12px;color:#cbd5e1'>{reason}</td>"
                f"<td style='color:#34d399;font-weight:600'>~${saved:.2f}</td></tr>"
            )
    else:
        event_rows = "<tr><td colspan='4' style='color:#94a3b8;text-align:center'>No automated guardrail triggers yet.</td></tr>"

    checked_attr = "checked" if int(settings.get("auto_pause_discounts") or 0) == 1 else ""
    disabled_attr = "" if pro_ready else "disabled"

    upgrade_cta = ""
    if not growth_ready:
        upgrade_cta = (
            f"<div style='margin-top:12px;padding:12px;background:#0f172a;border:1px solid #0284c7;border-radius:8px;display:flex;justify-content:space-between;align-items:center;gap:12px'>"
            f"<span style='font-size:13px;color:#e2e8f0'>Upgrade to <strong>Pro ($9.99/mo)</strong> to unlock full profit-leak analytics &amp; automated discount kill-switches.</span>"
            f"<a class='btn-link' target='_top' href='{pricing_url}'>Upgrade Suite</a></div>"
        )

    pro_lock_banner = ""
    if not pro_ready:
        pro_lock_banner = (
            f"<div style='margin-bottom:12px;padding:10px 12px;background:#0f172a;border:1px solid #f59e0b;border-radius:6px;display:flex;justify-content:space-between;align-items:center;gap:12px'>"
            f"<span style='font-size:13px;color:#fde68a'>🔒 Auto-Pause requires the <strong>Pro ($9.99/mo)</strong> plan. Free accounts still receive leak alerts &amp; recommendations.</span>"
            f"<a class='btn-link' target='_top' href='{pricing_url}'>Unlock Pro</a></div>"
        )

    return f"""
<div class="card">
  <h2><span>📊 Profit-Leak Intelligence ({summary['window_label']})</span> {tier_badge}</h2>
  <div class="grid" style="margin-bottom:14px">
    <div style="background:#0f172a;padding:12px;border-radius:8px;border:1px solid #334155">
      <div style="font-size:12px;color:#94a3b8">True Net Profit ({summary['total_orders']} orders)</div>
      <div style="font-size:22px;font-weight:700;color:{net_color};margin-top:4px">${summary['total_net']:.2f}</div>
    </div>
    <div style="background:#0f172a;padding:12px;border-radius:8px;border:1px solid #334155">
      <div style="font-size:12px;color:#94a3b8">Shipping Margin Leaks</div>
      <div style="font-size:22px;font-weight:700;color:#f87171;margin-top:4px">-${summary['total_ship_loss']:.2f}</div>
    </div>
    <div style="background:#0f172a;padding:12px;border-radius:8px;border:1px solid #334155">
      <div style="font-size:12px;color:#94a3b8">Payment Gateway Fees</div>
      <div style="font-size:22px;font-weight:700;color:#fbbf24;margin-top:4px">-${summary['total_fees']:.2f}</div>
    </div>
  </div>
  <div style="font-size:13px;color:#cbd5e1;font-weight:600;margin-top:8px">Top Discount Codes by Profit Impact</div>
  <table>
    <thead><tr><th>Code</th><th>Orders</th><th>Losing Orders</th><th>Discounts Given</th><th>Status</th></tr></thead>
    <tbody>{code_rows}</tbody>
  </table>
  {upgrade_cta}
</div>

<div class="card">
  <h2><span>🛑 Automated Discount Kill-Switch</span> <span class="badge-ok">PRO GUARDRAIL</span></h2>
  {pro_lock_banner}
  <form method="POST" action="/api/guardrails">
    <input type="hidden" name="shop" value="{safe_shop}">
    <label style="display:flex;align-items:center;gap:8px;color:#f8fafc;margin-bottom:14px;cursor:pointer">
      <input type="checkbox" name="auto_pause_discounts" value="1" {checked_attr} {disabled_attr} style="width:auto;margin:0">
      <span><strong>Auto-pause leaking discount codes in Shopify</strong> (deactivates safely without deleting)</span>
    </label>
    <div class="grid">
      <div>
        <label>Max Losing Orders / 24h</label>
        <input type="number" min="1" step="1" name="discount_neg_order_limit" value="{int(settings.get('discount_neg_order_limit') or 3)}" required>
      </div>
      <div>
        <label>Max Dollar Loss / 24h ($)</label>
        <input type="number" min="1" step="1" name="discount_loss_threshold_usd" value="{float(settings.get('discount_loss_threshold_usd') or 150.0):.2f}" required>
      </div>
      <div>
        <label>Fallback Shipping Cost ($)</label>
        <input type="number" min="0" step="0.25" name="default_shipping_cost" value="{float(settings.get('default_shipping_cost') or 6.50):.2f}" required>
      </div>
    </div>
    <button type="submit">Save Guardrail Rules</button>
  </form>
  <div style="font-size:13px;color:#cbd5e1;font-weight:600;margin-top:18px">Recent Guardrail Activity</div>
  <table>
    <thead><tr><th>Event</th><th>Target</th><th>Details</th><th>Est. Saved</th></tr></thead>
    <tbody>{event_rows}</tbody>
  </table>
</div>
"""


def get_existing_breakdown_ids(shop_domain: str, db_path: str = DEFAULT_DB_PATH):
    init_profit_tables(db_path)
    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT order_id FROM order_profit_breakdowns WHERE shop_domain = ?",
            (shop_domain,),
        ).fetchall()
    return {str(r["order_id"]) for r in rows}


def record_profit_breakdown(
    shop_domain: str,
    order_data: Dict[str, Any],
    res: Dict[str, Any],
    db_path: str = DEFAULT_DB_PATH,
) -> None:
    shop = (shop_domain or "").strip().lower()
    if not shop:
        return
    init_profit_tables(db_path)
    get_or_create_shop_settings(shop, db_path)
    ship_paid = extract_shipping_paid(order_data)
    ship_cost = float(res.get("est_shipping_cost") or 0.0)
    ship_delta = round(ship_paid - ship_cost, 2)
    codes = [
        str(d.get("code")).strip()
        for d in (order_data.get("discount_codes") or [])
        if d.get("code")
    ]
    reasons = [
        r.strip()
        for r in str(res.get("hold_reasons") or "").split("|")
        if r.strip() and r.strip() != "NONE"
    ]
    if ship_delta < 0:
        reasons.append(f"SHIPPING_LOSS (${abs(ship_delta):.2f})")

    save_order_breakdown(
        {
            "shop_domain": shop,
            "order_id": str(res.get("order_id") or order_data.get("id", "")),
            "order_name": res.get("order_number") or order_data.get("name", "#0000"),
            "created_at": order_data.get("created_at") or res.get("timestamp") or datetime.utcnow().isoformat(),
            "gross_line_items": float(order_data.get("total_line_items_price") or res.get("gross_revenue") or 0.0),
            "total_discounts": float(res.get("total_discounts") or order_data.get("total_discounts") or 0.0),
            "subtotal_price": float(order_data.get("subtotal_price") or res.get("gross_revenue") or 0.0),
            "shipping_paid": ship_paid,
            "actual_shipping_cost": ship_cost,
            "shipping_delta": ship_delta,
            "total_tax": float(order_data.get("total_tax") or 0.0),
            "total_charged": float(order_data.get("total_price") or res.get("gross_revenue") or 0.0),
            "total_cogs": float(res.get("total_cogs") or 0.0),
            "payment_gateway": str(res.get("payment_gateway") or "unknown"),
            "payment_fee": float(res.get("processing_fee") or 0.0),
            "true_net_profit": float(res.get("net_profit") or 0.0),
            "net_margin_pct": float(res.get("margin_pct") or 0.0),
            "discount_codes": codes,
            "leak_reasons": reasons,
            "missing_cogs_items": 0,
        },
        db_path,
    )


if __name__ == "__main__":
    assert resolve_plan_tier("FREE_PLAN") == "free"
    assert resolve_plan_tier("PRO_ACTIVE ($9.99/mo)") == "starter"
    assert resolve_plan_tier("PRO_ACTIVE (Growth)") == "growth"
    assert resolve_plan_tier("PRO_ACTIVE (Pro)") == "pro"
    test_html = render_profit_suite_cards("ticktron.myshopify.com", "FREE_PLAN", "test_suite.db")
    assert "Profit-Leak Intelligence" in test_html and "Automated Discount Kill-Switch" in test_html
    print("dashboard_suite.py self-test passed")
