import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

DEFAULT_DB_PATH = "margin_guard.db"


def get_conn(db_path: str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_profit_tables(db_path: str = DEFAULT_DB_PATH) -> None:
    """Create the Profit-Protection Suite tables if they do not exist."""
    with get_conn(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS shop_settings (
                shop_domain TEXT PRIMARY KEY,
                plan_tier TEXT NOT NULL DEFAULT 'starter',
                target_margin_pct REAL NOT NULL DEFAULT 25.0,
                default_payment_fee_pct REAL NOT NULL DEFAULT 2.9,
                default_payment_fee_fixed REAL NOT NULL DEFAULT 0.30,
                default_shipping_cost REAL NOT NULL DEFAULT 6.50,
                auto_pause_discounts INTEGER NOT NULL DEFAULT 0,
                discount_loss_threshold_usd REAL NOT NULL DEFAULT 150.0,
                discount_neg_order_limit INTEGER NOT NULL DEFAULT 3,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS order_profit_breakdowns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_domain TEXT NOT NULL,
                order_id TEXT NOT NULL,
                order_name TEXT,
                created_at TEXT NOT NULL,
                gross_line_items REAL NOT NULL,
                total_discounts REAL NOT NULL,
                subtotal_price REAL NOT NULL,
                shipping_paid REAL NOT NULL,
                actual_shipping_cost REAL NOT NULL,
                shipping_delta REAL NOT NULL,
                total_tax REAL NOT NULL,
                total_charged REAL NOT NULL,
                total_cogs REAL NOT NULL,
                payment_gateway TEXT,
                payment_fee REAL NOT NULL,
                true_net_profit REAL NOT NULL,
                net_margin_pct REAL NOT NULL,
                discount_codes_json TEXT NOT NULL DEFAULT '[]',
                leak_reasons_json TEXT NOT NULL DEFAULT '[]',
                missing_cogs_items INTEGER NOT NULL DEFAULT 0,
                UNIQUE(shop_domain, order_id)
            );

            CREATE TABLE IF NOT EXISTS guardrail_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_domain TEXT NOT NULL,
                event_type TEXT NOT NULL,
                target_id TEXT,
                target_label TEXT,
                reason TEXT NOT NULL,
                estimated_loss_prevented REAL DEFAULT 0.0,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_breakdowns_shop_date
                ON order_profit_breakdowns (shop_domain, created_at);
            """
        )


def get_or_create_shop_settings(
    shop_domain: str, db_path: str = DEFAULT_DB_PATH
) -> Dict[str, Any]:
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM shop_settings WHERE shop_domain = ?", (shop_domain,)
        ).fetchone()
        if row:
            return dict(row)

        now = datetime.utcnow().isoformat()
        conn.execute(
            """
            INSERT INTO shop_settings (shop_domain, updated_at)
            VALUES (?, ?)
            """,
            (shop_domain, now),
        )
        row = conn.execute(
            "SELECT * FROM shop_settings WHERE shop_domain = ?", (shop_domain,)
        ).fetchone()
        return dict(row)


def save_order_breakdown(
    breakdown: Dict[str, Any], db_path: str = DEFAULT_DB_PATH
) -> None:
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO order_profit_breakdowns (
                shop_domain, order_id, order_name, created_at,
                gross_line_items, total_discounts, subtotal_price,
                shipping_paid, actual_shipping_cost, shipping_delta,
                total_tax, total_charged, total_cogs,
                payment_gateway, payment_fee, true_net_profit, net_margin_pct,
                discount_codes_json, leak_reasons_json, missing_cogs_items
            ) VALUES (
                :shop_domain, :order_id, :order_name, :created_at,
                :gross_line_items, :total_discounts, :subtotal_price,
                :shipping_paid, :actual_shipping_cost, :shipping_delta,
                :total_tax, :total_charged, :total_cogs,
                :payment_gateway, :payment_fee, :true_net_profit, :net_margin_pct,
                :discount_codes_json, :leak_reasons_json, :missing_cogs_items
            )
            ON CONFLICT(shop_domain, order_id) DO UPDATE SET
                total_discounts = excluded.total_discounts,
                shipping_paid = excluded.shipping_paid,
                actual_shipping_cost = excluded.actual_shipping_cost,
                shipping_delta = excluded.shipping_delta,
                total_cogs = excluded.total_cogs,
                payment_fee = excluded.payment_fee,
                true_net_profit = excluded.true_net_profit,
                net_margin_pct = excluded.net_margin_pct,
                discount_codes_json = excluded.discount_codes_json,
                leak_reasons_json = excluded.leak_reasons_json,
                missing_cogs_items = excluded.missing_cogs_items
            """,
            {
                **breakdown,
                "discount_codes_json": json.dumps(breakdown.get("discount_codes", [])),
                "leak_reasons_json": json.dumps(breakdown.get("leak_reasons", [])),
            },
        )


def get_recent_discount_losses(
    shop_domain: str,
    discount_code: str,
    hours: int = 24,
    db_path: str = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Count negative-margin orders & total loss tied to a discount code in the last N hours."""
    cutoff = (datetime.utcnow() - timedelta(hours=hours)).isoformat()
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT true_net_profit, discount_codes_json
            FROM order_profit_breakdowns
            WHERE shop_domain = ?
              AND created_at >= ?
              AND true_net_profit < 0
            """,
            (shop_domain, cutoff),
        ).fetchall()

    neg_orders = 0
    total_loss = 0.0
    target_upper = discount_code.strip().upper()

    for row in rows:
        codes = [c.upper() for c in json.loads(row["discount_codes_json"])]
        if target_upper in codes:
            neg_orders += 1
            total_loss += abs(row["true_net_profit"])

    return {
        "discount_code": target_upper,
        "negative_orders": neg_orders,
        "total_loss_usd": round(total_loss, 2),
        "window_hours": hours,
    }


def log_guardrail_event(
    shop_domain: str,
    event_type: str,
    target_id: Optional[str],
    target_label: Optional[str],
    reason: str,
    estimated_loss_prevented: float = 0.0,
    db_path: str = DEFAULT_DB_PATH,
) -> None:
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO guardrail_events (
                shop_domain, event_type, target_id, target_label,
                reason, estimated_loss_prevented, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                shop_domain,
                event_type,
                target_id,
                target_label,
                reason,
                round(estimated_loss_prevented, 2),
                datetime.utcnow().isoformat(),
            ),
        )
