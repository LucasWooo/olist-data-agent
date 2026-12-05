"""Thread-safe, cached DuckDB data access layer for the Streamlit BI cockpit."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import streamlit as st


@st.cache_resource
def get_readonly_connection(db_path: str) -> duckdb.DuckDBPyConnection:
    """Hold a single read-only DuckDB connection per warehouse path."""
    return duckdb.connect(db_path, read_only=True)


def query_df(db_path: str | Path, sql: str, params: list[Any] | None = None) -> pd.DataFrame:
    """Execute a read-only query using a thread-local cursor for concurrency safety."""
    conn = get_readonly_connection(str(db_path))
    cur = conn.cursor()
    try:
        if params:
            return cur.execute(sql, params).df()
        return cur.execute(sql).df()
    finally:
        cur.close()


@st.cache_data(ttl=600, max_size=200)
def get_available_periods(db_path: str) -> dict[str, Any]:
    """Detect available accounting months and automatically pick latest complete (T, T-1)."""
    df = query_df(
        db_path,
        """
        SELECT
            strftime(order_purchase_month, '%Y-%m') AS period,
            SUM(total_orders)::BIGINT AS total_orders,
            SUM(delivered_orders)::BIGINT AS delivered_orders,
            SUM(delivered_gmv)::DOUBLE AS delivered_gmv
        FROM marts.mart_monthly_business_kpis
        GROUP BY 1
        ORDER BY 1 DESC
        """,
    )
    if df.empty:
        return {
            "periods": [],
            "complete_periods": [],
            "incomplete_periods": [],
            "default_target": None,
            "default_base": None,
            "table": df,
        }

    recent_med = float(df["total_orders"].head(12).median()) if len(df) >= 3 else float(df["total_orders"].median())
    threshold = recent_med * 0.35

    periods = df["period"].tolist()
    complete = [r["period"] for _, r in df.iterrows() if float(r["total_orders"]) >= threshold]
    incomplete = [r["period"] for _, r in df.iterrows() if float(r["total_orders"]) < threshold]

    if len(complete) >= 2:
        default_target, default_base = complete[0], complete[1]
    elif len(periods) >= 2:
        default_target, default_base = periods[0], periods[1]
    else:
        default_target = periods[0]
        default_base = periods[0]

    return {
        "periods": periods,
        "complete_periods": complete,
        "incomplete_periods": incomplete,
        "default_target": default_target,
        "default_base": default_base,
        "table": df,
    }


@st.cache_data(ttl=600, max_size=200)
def get_monthly_overview(db_path: str) -> pd.DataFrame:
    """Return monthly macro trend across orders, GMV, delivery rate, and perfect orders."""
    return query_df(
        db_path,
        """
        SELECT
            strftime(order_purchase_month, '%Y-%m') AS period,
            SUM(total_orders)::BIGINT AS total_orders,
            SUM(delivered_orders)::BIGINT AS delivered_orders,
            SUM(canceled_orders)::BIGINT AS canceled_orders,
            SUM(delivered_gmv)::DOUBLE AS delivered_gmv,
            SUM(placed_gmv)::DOUBLE AS placed_gmv,
            CASE WHEN SUM(delivered_orders) > 0
                 THEN SUM(delivered_gmv) / SUM(delivered_orders)
                 ELSE 0.0 END AS avg_order_value,
            CASE WHEN SUM(delivered_orders) > 0
                 THEN 100.0 * SUM(perfect_orders) / SUM(delivered_orders)
                 ELSE 0.0 END AS perfect_order_rate_pct
        FROM marts.mart_monthly_business_kpis
        GROUP BY 1
        ORDER BY 1 ASC
        """,
    )


@st.cache_data(ttl=600, max_size=200)
def get_cockpit_kpi_cards(db_path: str, target_period: str, base_period: str) -> list[dict[str, Any]]:
    """Compute 6 North-Star KPI cards with MoM delta and 12-month sparklines."""
    orders_df = query_df(
        db_path,
        """
        SELECT
            strftime(order_purchase_month, '%Y-%m') AS period,
            SUM(delivered_gmv)::DOUBLE AS delivered_gmv,
            SUM(CASE WHEN is_delivered THEN 1 ELSE 0 END)::BIGINT AS delivered_orders_count,
            CASE WHEN SUM(CASE WHEN is_delivered THEN 1 ELSE 0 END) > 0
                 THEN SUM(delivered_gmv) / SUM(CASE WHEN is_delivered THEN 1 ELSE 0 END)
                 ELSE 0.0 END AS avg_order_value,
            CASE WHEN SUM(CASE WHEN is_delivered THEN 1 ELSE 0 END) > 0
                 THEN 100.0 * SUM(CASE WHEN is_perfect_order THEN 1 ELSE 0 END)
                      / SUM(CASE WHEN is_delivered THEN 1 ELSE 0 END)
                 ELSE 0.0 END AS perfect_order_rate,
            CASE WHEN SUM(CASE WHEN is_delivered AND order_delivered_customer_date IS NOT NULL THEN 1 ELSE 0 END) > 0
                 THEN 100.0 * SUM(CASE WHEN is_delivered AND order_delivered_customer_date IS NOT NULL AND NOT is_delivery_late THEN 1 ELSE 0 END)
                      / SUM(CASE WHEN is_delivered AND order_delivered_customer_date IS NOT NULL THEN 1 ELSE 0 END)
                 ELSE 0.0 END AS on_time_delivery_rate
        FROM marts.fct_orders
        GROUP BY 1
        ORDER BY 1 ASC
        """,
    )

    credit_df = query_df(
        db_path,
        """
        SELECT
            strftime(order_purchase_month, '%Y-%m') AS period,
            100.0 * AVG(CASE WHEN credit_risk_tier = 'high_risk' THEN 1.0 ELSE 0.0 END) AS seller_high_risk_rate
        FROM marts.mart_seller_credit_health
        GROUP BY 1
        ORDER BY 1 ASC
        """,
    )

    merged = pd.merge(orders_df, credit_df, on="period", how="left").fillna(0.0)
    up_to_target = merged[merged["period"] <= target_period].tail(12)

    t_row = merged[merged["period"] == target_period]
    b_row = merged[merged["period"] == base_period]

    def _val(df_slice: pd.DataFrame, col: str) -> float:
        if df_slice.empty:
            return 0.0
        return float(df_slice.iloc[0][col])

    specs = [
        {
            "metric_name": "delivered_gmv",
            "title": "实际签收成交额",
            "domain": "交易营收",
            "col": "delivered_gmv",
            "format": "currency_brl",
            "delta_color": "normal",
            "starter_question": f"{target_period} 哪个州对实际签收成交额贡献最大？",
        },
        {
            "metric_name": "delivered_orders_count",
            "title": "已履约订单量",
            "domain": "交易营收",
            "col": "delivered_orders_count",
            "format": "integer",
            "delta_color": "normal",
            "starter_question": f"对比 {base_period} 和 {target_period}，各品类已履约订单量变化如何？",
        },
        {
            "metric_name": "avg_order_value",
            "title": "已履约客单价",
            "domain": "交易营收",
            "col": "avg_order_value",
            "format": "currency_brl_exact",
            "delta_color": "normal",
            "starter_question": f"{target_period} 各支付方式的客单价分别是多少？",
        },
        {
            "metric_name": "on_time_delivery_rate",
            "title": "准时送达率",
            "domain": "履约供应链",
            "col": "on_time_delivery_rate",
            "format": "percent",
            "delta_color": "normal",
            "starter_question": f"{target_period} 哪些州的准时送达率最低？",
        },
        {
            "metric_name": "perfect_order_rate",
            "title": "完美订单率",
            "domain": "履约供应链",
            "col": "perfect_order_rate",
            "format": "percent",
            "delta_color": "normal",
            "starter_question": f"{target_period} 影响完美订单率的主要维度是什么？",
        },
        {
            "metric_name": "seller_high_risk_rate",
            "title": "高风险授信商户占比",
            "domain": "商户授信风控",
            "col": "seller_high_risk_rate",
            "format": "percent",
            "delta_color": "inverse",
            "starter_question": f"{target_period} 高风险授信商户主要集中在哪些州和类目？",
        },
    ]

    cards: list[dict[str, Any]] = []
    for sp in specs:
        col = sp["col"]
        cur = _val(t_row, col)
        prev = _val(b_row, col)
        diff = cur - prev
        pct = (diff / prev * 100.0) if prev not in (0.0, None) else 0.0

        fmt = sp["format"]
        if fmt == "currency_brl":
            val_str = f"R$ {cur / 1_000_000:.2f}M" if cur >= 1_000_000 else f"R$ {cur:,.0f}"
            delta_str = f"{pct:+.1f}% ({diff:+,.0f})"
        elif fmt == "currency_brl_exact":
            val_str = f"R$ {cur:,.2f}"
            delta_str = f"{pct:+.1f}% ({diff:+.2f})"
        elif fmt == "integer":
            val_str = f"{int(round(cur)):,}"
            delta_str = f"{pct:+.1f}% ({int(round(diff)):+,})"
        else:
            val_str = f"{cur:.2f}%"
            delta_str = f"{diff:+.2f} pct"

        spark = [round(float(x), 4) for x in up_to_target[col].tolist()]
        cards.append(
            {
                **sp,
                "current_value": cur,
                "base_value": prev,
                "value_str": val_str,
                "delta_str": delta_str,
                "sparkline": spark,
            }
        )
    return cards


@st.cache_data(ttl=600, max_size=200)
def get_seller_risk_summary(db_path: str, target_period: str) -> pd.DataFrame:
    """Return seller credit risk tier breakdown for the selected month."""
    return query_df(
        db_path,
        """
        SELECT
            credit_risk_tier,
            COUNT(*)::BIGINT AS seller_months,
            SUM(monthly_gmv)::DOUBLE AS total_gmv,
            AVG(late_ship_rate) * 100.0 AS avg_late_ship_pct,
            AVG(one_star_review_rate) * 100.0 AS avg_one_star_pct
        FROM marts.mart_seller_credit_health
        WHERE strftime(order_purchase_month, '%Y-%m') = ?
        GROUP BY 1
        ORDER BY total_gmv DESC
        """,
        [target_period],
    )
