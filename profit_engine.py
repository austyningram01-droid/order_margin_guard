from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

# Default fallback gateway rates: (percent_fee, fixed_fee_usd)
GATEWAY_FEE_PRESETS: Dict[str, Tuple[float, float]] = {
    "shopify_payments": (2.9, 0.30),
    "paypal": (3.49, 0.49),
    "klarna": (5.99, 0.30),
    "afterpay": (6.0, 0.30),
    "shop_pay_installments": (5.9, 0.30),
}


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value) if value is not None else default
    except (ValueError, TypeError):
        return default


def estimate_payment_fee(
    order_payload: Dict[str, Any],
    total_charged: float,
    shop_settings: Dict[str, Any],
    exact_fee_override: Optional[float] = None,
) -> Tuple[str, float]:
    """Return (gateway_name, payment_fee_usd)."""
    gateways = order_payload.get("payment_gateway_names") or []
    gateway = str(gateways[0]).lower() if gateways else "unknown"

    if exact_fee_override is not None:
        return gateway, round(_to_float(exact_fee_override), 2)

    if total_charged <= 0:
        return gateway, 0.0

    fee_pct = _to_float(shop_settings.get("default_payment_fee_pct"), 2.9)
    fee_fixed = _to_float(shop_settings.get("default_payment_fee_fixed"), 0.30)

    for key, (preset_pct, preset_fixed) in GATEWAY_FEE_PRESETS.items():
        if key in gateway:
            fee_pct, fee_fixed = preset_pct, preset_fixed
            break

    fee = (total_charged * (fee_pct / 100.0)) + fee_fixed
    return gateway, round(fee, 2)


def extract_shipping_paid(order_payload: Dict[str, Any]) -> float:
    """Extract net shipping paid by the customer after shipping discounts."""
    shipping_lines = order_payload.get("shipping_lines") or []
    if shipping_lines:
        return round(
            sum(
                _to_float(line.get("discounted_price", line.get("price", 0.0)))
                for line in shipping_lines
            ),
            2,
        )
    shipping_set = order_payload.get("total_shipping_price_set") or {}
    shop_money = shipping_set.get("shop_money") or {}
    return round(_to_float(shop_money.get("amount"), 0.0), 2)


def calculate_order_profit(
    shop_domain: str,
    order_payload: Dict[str, Any],
    variant_cogs_map: Dict[str, float],
    shop_settings: Dict[str, Any],
    actual_shipping_cost: Optional[float] = None,
    exact_payment_fee: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute True Net Profit and identify profit-leak causes from a Shopify order webhook."""
    order_id = str(order_payload.get("id", ""))
    order_name = order_payload.get("name", f"#{order_id}")
    created_at = order_payload.get("created_at") or datetime.utcnow().isoformat()

    gross_line_items = round(_to_float(order_payload.get("total_line_items_price")), 2)
    total_discounts = round(_to_float(order_payload.get("total_discounts")), 2)
    subtotal_price = round(_to_float(order_payload.get("subtotal_price")), 2)
    total_tax = round(_to_float(order_payload.get("total_tax")), 2)
    total_charged = round(_to_float(order_payload.get("total_price")), 2)

    shipping_paid = extract_shipping_paid(order_payload)
    if actual_shipping_cost is None:
        line_items = order_payload.get("line_items") or []
        requires_shipping = any(item.get("requires_shipping", True) for item in line_items)
        ship_cost = (
            _to_float(shop_settings.get("default_shipping_cost"), 6.50)
            if requires_shipping
            else 0.0
        )
    else:
        ship_cost = _to_float(actual_shipping_cost)
    ship_cost = round(ship_cost, 2)
    shipping_delta = round(shipping_paid - ship_cost, 2)

    total_cogs = 0.0
    missing_cogs_items = 0
    for item in order_payload.get("line_items") or []:
        variant_id = str(item.get("variant_id") or "")
        qty = int(item.get("quantity") or 0)
        if variant_id in variant_cogs_map and variant_cogs_map[variant_id] is not None:
            total_cogs += _to_float(variant_cogs_map[variant_id]) * qty
        else:
            missing_cogs_items += 1
    total_cogs = round(total_cogs, 2)

    gateway, payment_fee = estimate_payment_fee(
        order_payload=order_payload,
        total_charged=total_charged,
        shop_settings=shop_settings,
        exact_fee_override=exact_payment_fee,
    )

    merchant_revenue = round(subtotal_price + shipping_paid, 2)
    true_net_profit = round(merchant_revenue - total_cogs - payment_fee - ship_cost, 2)
    net_margin_pct = (
        round((true_net_profit / merchant_revenue) * 100.0, 2)
        if merchant_revenue > 0
        else 0.0
    )

    raw_codes = order_payload.get("discount_codes") or []
    discount_codes: List[str] = [
        str(d.get("code")).strip() for d in raw_codes if d.get("code")
    ]
    discount_apps = order_payload.get("discount_applications") or []

    target_margin = _to_float(shop_settings.get("target_margin_pct"), 25.0)
    leak_reasons: List[str] = []

    if true_net_profit < 0:
        leak_reasons.append("NEGATIVE_NET_PROFIT")
    elif net_margin_pct < target_margin:
        leak_reasons.append("BELOW_TARGET_MARGIN")

    if shipping_delta < 0:
        leak_reasons.append(f"SHIPPING_LOSS (${abs(shipping_delta):.2f})")

    if len(discount_codes) > 1 or len(discount_apps) > 1:
        leak_reasons.append("STACKED_DISCOUNTS")

    if gross_line_items > 0 and (total_discounts / gross_line_items) >= 0.25:
        pct_off = round((total_discounts / gross_line_items) * 100.0, 1)
        leak_reasons.append(f"HEAVY_DISCOUNT ({pct_off}% off)")

    if missing_cogs_items > 0:
        leak_reasons.append(f"MISSING_COGS ({missing_cogs_items} item(s))")

    return {
        "shop_domain": shop_domain,
        "order_id": order_id,
        "order_name": order_name,
        "created_at": created_at,
        "gross_line_items": gross_line_items,
        "total_discounts": total_discounts,
        "subtotal_price": subtotal_price,
        "shipping_paid": shipping_paid,
        "actual_shipping_cost": ship_cost,
        "shipping_delta": shipping_delta,
        "total_tax": total_tax,
        "total_charged": total_charged,
        "total_cogs": total_cogs,
        "payment_gateway": gateway,
        "payment_fee": payment_fee,
        "true_net_profit": true_net_profit,
        "net_margin_pct": net_margin_pct,
        "discount_codes": discount_codes,
        "leak_reasons": leak_reasons,
        "missing_cogs_items": missing_cogs_items,
    }


def format_leak_alert_text(breakdown: Dict[str, Any]) -> str:
    """Format a crisp alert message for Slack, Discord, or Email."""
    codes = ", ".join(breakdown["discount_codes"]) or "None"
    reasons = ", ".join(breakdown["leak_reasons"]) or "None"
    status_emoji = "🚨" if breakdown["true_net_profit"] < 0 else "⚠️"

    return (
        f"{status_emoji} Margin Guard Profit Alert — Order {breakdown['order_name']}\n"
        f"• True Net Profit: ${breakdown['true_net_profit']:.2f} ({breakdown['net_margin_pct']:.1f}% margin)\n"
        f"• Item Subtotal: ${breakdown['subtotal_price']:.2f} (Discounts: -${breakdown['total_discounts']:.2f} | Codes: {codes})\n"
        f"• COGS: -${breakdown['total_cogs']:.2f}\n"
        f"• Payment Fee ({breakdown['payment_gateway']}): -${breakdown['payment_fee']:.2f}\n"
        f"• Shipping Net: ${breakdown['shipping_delta']:.2f} "
        f"(Paid ${breakdown['shipping_paid']:.2f} vs Cost ${breakdown['actual_shipping_cost']:.2f})\n"
        f"• Leak Flags: {reasons}"
    )


if __name__ == "__main__":
    from profit_db import init_profit_tables, get_or_create_shop_settings, save_order_breakdown

    init_profit_tables("test_margin_guard.db")
    settings = get_or_create_shop_settings("demo-store.myshopify.com", "test_margin_guard.db")

    sample_order = {
        "id": 99001122,
        "name": "#1042",
        "total_line_items_price": "40.00",
        "total_discounts": "12.00",
        "subtotal_price": "28.00",
        "total_tax": "2.24",
        "total_price": "30.24",
        "payment_gateway_names": ["klarna"],
        "shipping_lines": [{"title": "Free Shipping", "price": "0.00", "discounted_price": "0.00"}],
        "discount_codes": [{"code": "VIP30", "amount": "12.00", "type": "percentage"}],
        "discount_applications": [{"type": "discount_code", "value": "30.0"}],
        "line_items": [{"variant_id": 123456, "quantity": 1, "requires_shipping": True}],
    }

    cogs_lookup = {"123456": 21.00}
    result = calculate_order_profit("demo-store.myshopify.com", sample_order, cogs_lookup, settings)
    save_order_breakdown(result, "test_margin_guard.db")

    print(format_leak_alert_text(result))
