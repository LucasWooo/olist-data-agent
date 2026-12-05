"""Offline rule-based LLM hook for interactive demo mode when no API key is configured."""

from __future__ import annotations

from typing import Any


def offline_demo_hook(stage: str, payload: dict[str, Any]) -> str:
    """Deterministic SQL & summary hook for offline Streamlit demonstration.

    All generated SQL is executed against the real DuckDB warehouse via
    guardrails and retry_engine.
    """
    if stage == "generate_sql":
        question = str(payload.get("question", "")).lower()
        resolved_metric = str(payload.get("resolved_metric") or "").lower()

        # Intentional self-healing demo trigger
        if "自愈" in question or "self-heal" in question or "报错" in question:
            return (
                "SELECT order_purchase_month, SUM(non_existent_gmv_col) AS total_gmv "
                "FROM marts.mart_monthly_business_kpis GROUP BY 1 ORDER BY 1"
            )

        if resolved_metric == "gmv_placed" or "下单" in question:
            return (
                "SELECT STRFTIME(order_purchase_month, '%Y-%m') AS order_month, "
                "ROUND(SUM(placed_gmv), 2) AS placed_gmv, "
                "COUNT(DISTINCT order_id) AS order_count "
                "FROM marts.fct_orders "
                "WHERE order_purchase_month IS NOT NULL "
                "GROUP BY 1 ORDER BY 1 DESC LIMIT 12"
            )

        if resolved_metric == "gmv_paid" or "支付" in question or "付款" in question:
            return (
                "SELECT STRFTIME(order_purchase_month, '%Y-%m') AS order_month, "
                "ROUND(SUM(total_payment_value), 2) AS paid_gmv, "
                "COUNT(DISTINCT order_id) AS order_count "
                "FROM marts.fct_orders "
                "WHERE order_purchase_month IS NOT NULL "
                "GROUP BY 1 ORDER BY 1 DESC LIMIT 12"
            )

        if resolved_metric == "gmv_delivered" or "签收" in question or "成交额" in question or "gmv" in question:
            return (
                "SELECT STRFTIME(order_purchase_month, '%Y-%m') AS order_month, "
                "ROUND(SUM(delivered_gmv), 2) AS delivered_gmv, "
                "COUNT(DISTINCT order_id) AS order_count "
                "FROM marts.fct_orders "
                "WHERE order_purchase_month IS NOT NULL "
                "GROUP BY 1 ORDER BY 1 DESC LIMIT 12"
            )

        if resolved_metric == "seller_prep_delay_rate" or "备货" in question:
            return (
                "SELECT customer_state, "
                "COUNT(*) AS total_orders, "
                "ROUND(100.0 * AVG(CASE WHEN is_seller_ship_late THEN 1.0 ELSE 0.0 END), 2) "
                "AS seller_prep_delay_rate_pct "
                "FROM marts.fct_orders "
                "WHERE customer_state IS NOT NULL "
                "GROUP BY 1 ORDER BY total_orders DESC LIMIT 15"
            )

        if resolved_metric == "carrier_delivery_delay_rate" or "物流" in question or "延误" in question:
            return (
                "SELECT customer_state, "
                "COUNT(*) AS total_orders, "
                "ROUND(100.0 * AVG(CASE WHEN is_delivery_late THEN 1.0 ELSE 0.0 END), 2) "
                "AS carrier_delivery_delay_rate_pct "
                "FROM marts.fct_orders "
                "WHERE customer_state IS NOT NULL "
                "GROUP BY 1 ORDER BY total_orders DESC LIMIT 15"
            )

        if "授信" in question or "风险" in question or "商户" in question:
            return (
                "SELECT credit_risk_tier, "
                "COUNT(*) AS seller_month_records, "
                "ROUND(AVG(monthly_gmv), 2) AS avg_monthly_gmv, "
                "ROUND(100.0 * AVG(cancel_rate), 2) AS avg_cancel_rate_pct, "
                "ROUND(100.0 * AVG(one_star_review_rate), 2) AS avg_one_star_rate_pct "
                "FROM marts.mart_seller_credit_health "
                "GROUP BY 1 ORDER BY seller_month_records DESC"
            )

        if "复购" in question or "客户" in question:
            return (
                "SELECT is_repeat_customer, "
                "COUNT(*) AS customer_count, "
                "ROUND(100.0 * COUNT(*) / SUM(COUNT(*)) OVER (), 2) AS pct_share "
                "FROM marts.dim_customers "
                "GROUP BY 1 ORDER BY customer_count DESC"
            )

        # Default summary query
        return (
            "SELECT STRFTIME(order_purchase_month, '%Y-%m') AS order_month, "
            "COUNT(DISTINCT order_id) AS total_orders, "
            "ROUND(SUM(total_payment_value), 2) AS paid_gmv "
            "FROM marts.fct_orders "
            "WHERE order_purchase_month IS NOT NULL "
            "GROUP BY 1 ORDER BY 1 DESC LIMIT 12"
        )

    if stage == "repair_sql":
        return (
            "SELECT STRFTIME(order_purchase_month, '%Y-%m') AS order_month, "
            "ROUND(SUM(total_payment_value), 2) AS total_gmv, "
            "SUM(total_orders) AS total_orders "
            "FROM marts.mart_monthly_business_kpis "
            "GROUP BY 1 ORDER BY 1 DESC LIMIT 12"
        )

    if stage == "summarize":
        rows = payload.get("rows", [])
        row_count = payload.get("row_count", len(rows))
        cols = payload.get("columns", [])
        if not rows:
            return "离线演示模式：查询执行成功，但未返回匹配记录。"
        preview = ", ".join(f"{k}={rows[0].get(k)}" for k in cols[:4])
        return (
            f"离线演示模式：已在真实 DuckDB 数仓执行查询，共返回 {row_count} 行结果。"
            f"首行摘要：{preview}。"
        )

    return ""
