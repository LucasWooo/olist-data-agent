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


def _quote_table_ref(table_ref: str) -> str:
    parts = [p.strip() for p in table_ref.split(".") if p.strip()]
    return ".".join('"' + p.replace('"', '""') + '"' for p in parts)


def _normalize_percent_scale(val: float, sql_expr: str) -> float:
    """Convert 0-1 ratio metrics to 0-100 percentage scale when expression does not multiply by 100."""
    if "100" in sql_expr:
        return val
    if -1.5 <= val <= 1.5:
        return val * 100.0
    return val


def format_metric_display(
    cur: float | None,
    prev: float | None,
    fmt: str,
    sql_expr: str = "",
) -> tuple[str, str, float | None]:
    """Format current value, MoM delta string, and relative pct change (0.05 = +5%)."""
    if cur is None:
        return "N/A", "无对比数据", None

    if fmt == "percent":
        c_disp = _normalize_percent_scale(cur, sql_expr)
        val_str = f"{c_disp:.2f}%"
        if prev is None:
            return val_str, "全量静态口径", None
        p_disp = _normalize_percent_scale(prev, sql_expr)
        diff_pt = c_disp - p_disp
        rel_pct = ((c_disp - p_disp) / abs(p_disp)) if abs(p_disp) > 1e-12 else 0.0
        delta_str = f"{diff_pt:+.2f} pct ({rel_pct * 100:+.1f}%)"
        return val_str, delta_str, rel_pct

    if fmt == "currency_brl":
        val_str = f"R$ {cur / 1_000_000:.2f}M" if abs(cur) >= 1_000_000 else f"R$ {cur:,.2f}"
        if prev is None:
            return val_str, "全量静态口径", None
        diff = cur - prev
        rel_pct = (diff / abs(prev)) if abs(prev) > 1e-12 else 0.0
        delta_str = f"{rel_pct * 100:+.1f}% ({diff:+,.0f})"
        return val_str, delta_str, rel_pct

    if fmt == "integer":
        val_str = f"{int(round(cur)):,}"
        if prev is None:
            return val_str, "全量静态口径", None
        diff = cur - prev
        rel_pct = (diff / abs(prev)) if abs(prev) > 1e-12 else 0.0
        delta_str = f"{rel_pct * 100:+.1f}% ({int(round(diff)):+,})"
        return val_str, delta_str, rel_pct

    val_str = f"{cur:,.4f}"
    if prev is None:
        return val_str, "全量静态口径", None
    diff = cur - prev
    rel_pct = (diff / abs(prev)) if abs(prev) > 1e-12 else 0.0
    delta_str = f"{rel_pct * 100:+.1f}% ({diff:+.4f})"
    return val_str, delta_str, rel_pct


def _load_certified_metrics(semantic_dict_path: str) -> list[dict[str, Any]]:
    import json

    p = Path(semantic_dict_path)
    if not p.exists():
        return []
    text = p.read_text(encoding="utf-8")
    if not text.strip():
        return []
    data = json.loads(text)
    return [m for m in data.get("metrics", []) if m.get("tier", "certified") == "certified"]


@st.cache_data(ttl=600, max_size=200)
def get_certified_metrics_snapshot(
    db_path: str,
    semantic_dict_path: str,
    target_period: str,
    base_period: str,
) -> dict[str, dict[str, Any]]:
    """Evaluate all certified metrics for (target_period, base_period) using safe read-only queries."""
    certified = _load_certified_metrics(semantic_dict_path)
    snapshots: dict[str, dict[str, Any]] = {}

    for m in certified:
        name = str(m.get("name") or "")
        base_table = str(m.get("base_table") or "")
        expr = str(m.get("sql_expression") or "")
        if not name or not base_table or not expr:
            continue

        time_col = m.get("default_time_col")
        filter_cond = (m.get("filter_condition") or "").strip()
        where_prefix = f"WHERE ({filter_cond})" if filter_cond else ""
        quoted_tbl = _quote_table_ref(base_table)
        fmt = str(m.get("format") or "number")
        direction = str(m.get("direction") or "higher_is_better")
        threshold = float(m.get("alert_threshold_pct") or 0.05)

        cur_val: float | None = None
        prev_val: float | None = None
        period_comparable = False

        try:
            if time_col == "order_purchase_month":
                period_comparable = True
                period_where = (
                    f"{where_prefix} AND strftime({time_col}, '%Y-%m') IN (?, ?)"
                    if where_prefix
                    else f"WHERE strftime({time_col}, '%Y-%m') IN (?, ?)"
                )
                sql = (
                    f"SELECT strftime({time_col}, '%Y-%m') AS period, ({expr})::DOUBLE AS val "
                    f"FROM {quoted_tbl} {period_where} GROUP BY 1"
                )
                df = query_df(db_path, sql, [target_period, base_period])
                val_map = {str(r["period"]): (None if pd.isna(r["val"]) else float(r["val"])) for _, r in df.iterrows()}
                cur_val = val_map.get(target_period)
                prev_val = val_map.get(base_period)
            else:
                sql = f"SELECT ({expr})::DOUBLE AS val FROM {quoted_tbl} {where_prefix}"
                df = query_df(db_path, sql)
                if not df.empty and not pd.isna(df.iloc[0]["val"]):
                    cur_val = float(df.iloc[0]["val"])
        except Exception:
            cur_val = None
            prev_val = None

        val_str, delta_str, rel_pct = format_metric_display(cur_val, prev_val, fmt, expr)

        is_alert = False
        is_deterioration = False
        severity = "normal"
        if period_comparable and rel_pct is not None and abs(rel_pct) >= threshold:
            is_alert = True
            if (direction == "higher_is_better" and rel_pct < 0) or (
                direction == "lower_is_better" and rel_pct > 0
            ):
                is_deterioration = True
                severity = "critical"
            else:
                severity = "positive"

        snapshots[name] = {
            "name": name,
            "display_name": m.get("display_name") or name,
            "domain": m.get("domain") or "通用",
            "level": int(m.get("level", 1)),
            "parent_metric": m.get("parent_metric"),
            "edge_type": m.get("edge_type") or "identity",
            "base_table": base_table,
            "metric_type": m.get("metric_type") or "additive",
            "direction": direction,
            "format": fmt,
            "alert_threshold_pct": threshold,
            "drill_down_dimensions": list(m.get("drill_down_dimensions") or []),
            "ai_hint": m.get("ai_hint") or "",
            "starter_questions": list(m.get("starter_questions") or []),
            "current_value": cur_val,
            "base_value": prev_val,
            "value_str": val_str,
            "delta_str": delta_str,
            "rel_pct": rel_pct,
            "period_comparable": period_comparable,
            "is_alert": is_alert,
            "is_deterioration": is_deterioration,
            "severity": severity,
        }

    return snapshots


@st.cache_data(ttl=600, max_size=200)
def get_anomaly_radar(
    db_path: str,
    semantic_dict_path: str,
    target_period: str,
    base_period: str,
    *,
    domain: str | None = None,
) -> list[dict[str, Any]]:
    """Scan certified metrics and return threshold-breaching anomalies sorted by severity."""
    snapshots = get_certified_metrics_snapshot(db_path, semantic_dict_path, target_period, base_period)
    alerts = [
        item
        for item in snapshots.values()
        if item["is_alert"] and (domain is None or domain == "全部" or item["domain"] == domain)
    ]

    def _sort_key(item: dict[str, Any]) -> tuple[int, float]:
        # Critical deteriorations first, then positive spikes; within group sort by breach ratio desc
        sev_rank = 0 if item["is_deterioration"] else 1
        thr = max(float(item["alert_threshold_pct"]), 1e-6)
        breach_ratio = abs(float(item["rel_pct"] or 0.0)) / thr
        return (sev_rank, -breach_ratio)

    alerts.sort(key=_sort_key)
    return alerts


def build_metric_tree_by_domain(
    snapshots: dict[str, dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Organize certified metrics into a 3-level tree (L0 -> L1 -> L2/Dimensions) per business domain."""
    from mcp_server.drilldown import get_dimension_label

    domain_order = ["交易营收", "履约供应链", "商户授信风控"]
    by_domain: dict[str, list[dict[str, Any]]] = {d: [] for d in domain_order}

    children_map: dict[str, list[dict[str, Any]]] = {}
    for item in snapshots.values():
        parent = item.get("parent_metric")
        if parent:
            children_map.setdefault(str(parent), []).append(item)

    for items in children_map.values():
        items.sort(key=lambda x: (0 if x["edge_type"] == "identity" else 1, x["level"], x["name"]))

    def _attach_subtree(node: dict[str, Any], visited: set[str]) -> dict[str, Any]:
        node_copy = dict(node)
        node_copy["dimension_leaves"] = [
            {"column": d, "label": get_dimension_label(d)}
            for d in node.get("drill_down_dimensions") or []
            if d != "order_purchase_month"
        ]
        kids: list[dict[str, Any]] = []
        for child in children_map.get(node["name"], []):
            if child["name"] in visited:
                continue
            kids.append(_attach_subtree(child, visited | {child["name"]}))
        node_copy["children"] = kids
        return node_copy

    for item in snapshots.values():
        dom = item.get("domain") or "通用"
        parent = item.get("parent_metric")
        is_root = item.get("level", 1) == 0 or not parent or parent not in snapshots
        if is_root:
            by_domain.setdefault(dom, []).append(_attach_subtree(item, {item["name"]}))

    for dom, roots in by_domain.items():
        roots.sort(key=lambda x: (x.get("level", 0), x["name"]))

    return {k: v for k, v in by_domain.items() if v}


# =====================================================================
# Prototype-Driven 70/30 Dual-Pane Cockpit Real DuckDB Queries
# =====================================================================

BRAZIL_STATE_NAMES: dict[str, str] = {
    "SP": "圣保罗",
    "RJ": "里约热内卢",
    "MG": "米纳斯",
    "RS": "南里奥格兰德",
    "PR": "巴拉那",
    "SC": "圣卡塔琳娜",
    "BA": "巴伊亚",
    "DF": "联邦区",
    "ES": "圣灵州",
    "GO": "戈亚斯",
    "PE": "伯南布哥",
    "CE": "塞阿拉",
    "PA": "帕拉",
    "MT": "马托格罗索",
    "MA": "马拉尼昂",
    "MS": "南马托格罗索",
    "PB": "帕拉伊巴",
    "PI": "皮奥伊",
    "RN": "北里奥格兰德",
    "AL": "阿拉戈斯",
    "SE": "塞尔希培",
    "TO": "托坎廷斯",
    "RO": "朗多尼亚",
    "AM": "亚马孙",
    "AC": "阿克里",
    "AP": "阿马帕",
    "RR": "罗赖马",
}


def _period_scope_clause(period_scope: str, target_period: str | None) -> tuple[str, list[Any]]:
    """Build SQL WHERE predicate for global period scope selector."""
    if period_scope == "month" and target_period:
        return "strftime(order_purchase_month, '%Y-%m') = ?", [target_period]
    if period_scope == "recent_6m" and target_period:
        return (
            "strftime(order_purchase_month, '%Y-%m') <= ? "
            "AND order_purchase_month >= (CAST(? || '-01' AS DATE) - INTERVAL 5 MONTH)",
            [target_period, target_period],
        )
    return "1=1", []


@st.cache_data(ttl=600, max_size=200)
def get_state_geo_overview(
    db_path: str,
    period_scope: str = "all",
    target_period: str | None = None,
) -> pd.DataFrame:
    """Return real per-state GMV, freight ratio, late delivery rate, review score & 1-star share."""
    p_clause, params = _period_scope_clause(period_scope, target_period)
    df = query_df(
        db_path,
        f"""
        SELECT
            customer_state AS state_code,
            COUNT(*)::BIGINT AS total_orders,
            SUM(CASE WHEN is_delivered THEN 1 ELSE 0 END)::BIGINT AS delivered_orders,
            ROUND(SUM(delivered_gmv)::DOUBLE, 2) AS delivered_gmv,
            CASE WHEN SUM(items_price_total) > 0
                 THEN ROUND(100.0 * SUM(items_freight_total) / SUM(items_price_total), 2)
                 ELSE 0.0 END AS freight_ratio_pct,
            CASE WHEN SUM(CASE WHEN is_delivered AND order_delivered_customer_date IS NOT NULL THEN 1 ELSE 0 END) > 0
                 THEN ROUND(
                     100.0 * SUM(CASE WHEN is_delivered AND is_delivery_late THEN 1 ELSE 0 END)
                     / SUM(CASE WHEN is_delivered AND order_delivered_customer_date IS NOT NULL THEN 1 ELSE 0 END),
                     2
                 )
                 ELSE 0.0 END AS late_delivery_rate_pct,
            ROUND(AVG(avg_review_score), 2) AS avg_review_score,
            ROUND(100.0 * AVG(CASE WHEN has_one_star_review THEN 1.0 ELSE 0.0 END), 2) AS one_star_rate_pct,
            ROUND(AVG(CASE WHEN is_delivered AND NOT has_timestamp_anomaly
                           THEN date_diff('day', order_purchase_date, CAST(order_delivered_customer_date AS DATE))
                           ELSE NULL END), 1) AS avg_delivery_days
        FROM marts.fct_orders
        WHERE customer_state IS NOT NULL AND NOT is_canceled AND ({p_clause})
        GROUP BY 1
        ORDER BY delivered_gmv DESC
        """,
        params or None,
    )
    if not df.empty:
        df["state_name"] = df["state_code"].map(lambda c: BRAZIL_STATE_NAMES.get(str(c), str(c)))
    return df


@st.cache_data(ttl=600, max_size=200)
def get_dual_pane_kpi_summary(
    db_path: str,
    period_scope: str = "all",
    target_period: str | None = None,
    state_code: str = "ALL",
) -> dict[str, Any]:
    """Compute the 4 prototype North-Star KPIs (GMV, On-Time Rate, Avg Score/1-Star, Repeat Rate)."""
    p_clause, params = _period_scope_clause(period_scope, target_period)
    s_clause = "1=1"
    all_params = list(params)
    if state_code and state_code != "ALL":
        s_clause = "customer_state = ?"
        all_params.append(state_code)

    df = query_df(
        db_path,
        f"""
        SELECT
            SUM(delivered_gmv)::DOUBLE AS delivered_gmv,
            COUNT(*)::BIGINT AS valid_orders,
            SUM(CASE WHEN is_delivered THEN 1 ELSE 0 END)::BIGINT AS delivered_orders,
            CASE WHEN SUM(CASE WHEN is_delivered AND order_delivered_customer_date IS NOT NULL THEN 1 ELSE 0 END) > 0
                 THEN 100.0 * SUM(CASE WHEN is_delivered AND order_delivered_customer_date IS NOT NULL AND NOT is_delivery_late THEN 1 ELSE 0 END)
                      / SUM(CASE WHEN is_delivered AND order_delivered_customer_date IS NOT NULL THEN 1 ELSE 0 END)
                 ELSE 0.0 END AS on_time_rate_pct,
            AVG(avg_review_score)::DOUBLE AS avg_review_score,
            100.0 * AVG(CASE WHEN has_one_star_review THEN 1.0 ELSE 0.0 END) AS one_star_rate_pct,
            CASE WHEN SUM(items_price_total) > 0
                 THEN 100.0 * SUM(items_freight_total) / SUM(items_price_total)
                 ELSE 0.0 END AS freight_ratio_pct
        FROM marts.fct_orders
        WHERE NOT is_canceled AND ({p_clause}) AND ({s_clause})
        """,
        all_params or None,
    )

    rep_params: list[Any] = []
    rep_where = "1=1"
    if state_code and state_code != "ALL":
        rep_where = "customer_state = ?"
        rep_params.append(state_code)
    rep_df = query_df(
        db_path,
        f"""
        SELECT
            COUNT(*)::BIGINT AS total_customers,
            SUM(CASE WHEN is_repeat_customer THEN 1 ELSE 0 END)::BIGINT AS repeat_customers,
            100.0 * AVG(CASE WHEN is_repeat_customer THEN 1.0 ELSE 0.0 END) AS repeat_rate_pct
        FROM marts.dim_customers
        WHERE {rep_where}
        """,
        rep_params or None,
    )

    r = df.iloc[0] if not df.empty else {}
    rr = rep_df.iloc[0] if not rep_df.empty else {}
    gmv = float(r.get("delivered_gmv") or 0.0) if not pd.isna(r.get("delivered_gmv", 0.0)) else 0.0
    ontime = float(r.get("on_time_rate_pct") or 0.0) if not pd.isna(r.get("on_time_rate_pct", 0.0)) else 0.0
    score = float(r.get("avg_review_score") or 0.0) if not pd.isna(r.get("avg_review_score", 0.0)) else 0.0
    one_star = float(r.get("one_star_rate_pct") or 0.0) if not pd.isna(r.get("one_star_rate_pct", 0.0)) else 0.0
    freight_pct = float(r.get("freight_ratio_pct") or 0.0) if not pd.isna(r.get("freight_ratio_pct", 0.0)) else 0.0
    rep_rate = float(rr.get("repeat_rate_pct") or 0.0) if not pd.isna(rr.get("repeat_rate_pct", 0.0)) else 0.0
    rep_cnt = int(rr.get("repeat_customers") or 0) if not pd.isna(rr.get("repeat_customers", 0)) else 0

    return {
        "delivered_gmv": gmv,
        "gmv_str": f"R$ {gmv / 1_000_000:.2f}M" if gmv >= 1_000_000 else f"R$ {gmv:,.0f}",
        "valid_orders": int(r.get("valid_orders") or 0),
        "on_time_rate_pct": ontime,
        "late_rate_pct": max(0.0, 100.0 - ontime),
        "avg_review_score": score,
        "one_star_rate_pct": one_star,
        "freight_ratio_pct": freight_pct,
        "repeat_rate_pct": rep_rate,
        "repeat_customers": rep_cnt,
    }


@st.cache_data(ttl=600, max_size=200)
def get_delay_vs_score_curve(
    db_path: str,
    period_scope: str = "all",
    target_period: str | None = None,
    state_code: str = "ALL",
) -> pd.DataFrame:
    """Bucket delivery_delay_days to expose the review-score cliff after >3 days delay."""
    p_clause, params = _period_scope_clause(period_scope, target_period)
    s_clause = "1=1"
    all_params = list(params)
    if state_code and state_code != "ALL":
        s_clause = "customer_state = ?"
        all_params.append(state_code)

    return query_df(
        db_path,
        f"""
        WITH bucketed AS (
            SELECT
                CASE
                    WHEN delivery_delay_days <= -4 THEN 1
                    WHEN delivery_delay_days BETWEEN -3 AND -1 THEN 2
                    WHEN delivery_delay_days = 0 THEN 3
                    WHEN delivery_delay_days BETWEEN 1 AND 2 THEN 4
                    WHEN delivery_delay_days BETWEEN 3 AND 5 THEN 5
                    WHEN delivery_delay_days BETWEEN 6 AND 10 THEN 6
                    ELSE 7
                END AS sort_idx,
                CASE
                    WHEN delivery_delay_days <= -4 THEN '提前>3天'
                    WHEN delivery_delay_days BETWEEN -3 AND -1 THEN '提前1-3天'
                    WHEN delivery_delay_days = 0 THEN '准时(0天)'
                    WHEN delivery_delay_days BETWEEN 1 AND 2 THEN '延迟1-2天'
                    WHEN delivery_delay_days BETWEEN 3 AND 5 THEN '延迟3-5天'
                    WHEN delivery_delay_days BETWEEN 6 AND 10 THEN '延迟6-10天'
                    ELSE '延迟>10天'
                END AS delay_bucket,
                avg_review_score
            FROM marts.fct_orders
            WHERE is_delivered = TRUE
              AND delivery_delay_days IS NOT NULL
              AND avg_review_score IS NOT NULL
              AND ({p_clause}) AND ({s_clause})
        )
        SELECT
            sort_idx,
            delay_bucket,
            COUNT(*)::BIGINT AS order_count,
            ROUND(AVG(avg_review_score), 2) AS avg_score
        FROM bucketed
        GROUP BY 1, 2
        ORDER BY 1 ASC
        """,
        all_params or None,
    )


@st.cache_data(ttl=600, max_size=200)
def get_payment_and_installment_stats(
    db_path: str,
    period_scope: str = "all",
    target_period: str | None = None,
    state_code: str = "ALL",
) -> dict[str, pd.DataFrame]:
    """Return payment type distribution and credit-card 1-10 installment AOV breakdown."""
    p_clause, params = _period_scope_clause(period_scope, target_period)
    s_clause = "1=1"
    all_params = list(params)
    if state_code and state_code != "ALL":
        s_clause = "customer_state = ?"
        all_params.append(state_code)

    share_df = query_df(
        db_path,
        f"""
        SELECT
            primary_payment_type AS payment_type,
            COUNT(*)::BIGINT AS orders,
            ROUND(100.0 * COUNT(*) / NULLIF(SUM(COUNT(*)) OVER (), 0), 2) AS share_pct,
            ROUND(AVG(total_payment_value), 2) AS avg_order_value
        FROM marts.fct_orders
        WHERE NOT is_canceled AND primary_payment_type <> 'unknown' AND ({p_clause}) AND ({s_clause})
        GROUP BY 1
        ORDER BY orders DESC
        """,
        all_params or None,
    )

    inst_df = query_df(
        db_path,
        f"""
        SELECT
            max_payment_installments AS installments,
            COUNT(*)::BIGINT AS orders,
            ROUND(AVG(total_payment_value), 2) AS avg_order_value
        FROM marts.fct_orders
        WHERE NOT is_canceled
          AND primary_payment_type = 'credit_card'
          AND max_payment_installments BETWEEN 1 AND 10
          AND ({p_clause}) AND ({s_clause})
        GROUP BY 1
        ORDER BY 1 ASC
        """,
        all_params or None,
    )
    return {"share": share_df, "installments": inst_df}


@st.cache_data(ttl=600, max_size=200)
def get_late_orders_sample(
    db_path: str,
    period_scope: str = "all",
    target_period: str | None = None,
    state_code: str = "ALL",
    limit: int = 20,
) -> pd.DataFrame:
    """Return high-risk late delivered orders with low review scores for drill-down inspection."""
    p_clause, params = _period_scope_clause(period_scope, target_period)
    s_clause = "1=1"
    all_params = list(params)
    if state_code and state_code != "ALL":
        s_clause = "customer_state = ?"
        all_params.append(state_code)

    return query_df(
        db_path,
        f"""
        SELECT
            LEFT(order_id, 10) AS 订单编号,
            customer_state AS 买家州,
            primary_seller_state AS 卖家州,
            primary_product_category_en AS 商品类目,
            delivery_delay_days AS 延迟天数,
            ROUND(avg_review_score, 1) AS 评分,
            ROUND(delivered_gmv, 2) AS 订单金额_BRL,
            CASE WHEN items_price_total > 0
                 THEN ROUND(100.0 * items_freight_total / items_price_total, 1)
                 ELSE 0.0 END AS 运费占比_pct
        FROM marts.fct_orders
        WHERE is_delivered = TRUE
          AND is_delivery_late = TRUE
          AND delivery_delay_days > 0
          AND ({p_clause}) AND ({s_clause})
        ORDER BY delivery_delay_days DESC, COALESCE(avg_review_score, 5.0) ASC
        LIMIT {int(limit)}
        """,
        all_params or None,
    )

