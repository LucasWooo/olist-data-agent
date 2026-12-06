"""Generic multi-dimensional variance attribution engine for additive and ratio metrics."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp

from mcp_server.attribution import register_attribution_handler
from mcp_server.config import WarehouseConfig
from mcp_server.metrics_store import MetricsStore

TEXT_TYPES = {"VARCHAR", "TEXT", "STRING", "CHAR", "BPCHAR", "BOOLEAN"}
TEMPORAL_TYPES = {"DATE", "TIMESTAMP", "TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE", "DATETIME"}

# Multiplicative accounting identities supported by zero-residual LMDI-I decomposition
MULTIPLICATIVE_IDENTITIES: dict[str, dict[str, Any]] = {
    "delivered_gmv": {
        "formula": "实际签收成交额 = 已履约订单量 × 已履约客单价",
        "factors": [
            ("delivered_orders_count", "已履约订单量", "SUM(CASE WHEN is_delivered THEN 1 ELSE 0 END)"),
            (
                "avg_order_value",
                "已履约客单价",
                "SUM(delivered_gmv) / NULLIF(SUM(CASE WHEN is_delivered THEN 1 ELSE 0 END), 0)",
            ),
        ],
    },
    "placed_gmv": {
        "formula": "下单成交额 = 下单订单量 × 下单客单价",
        "factors": [
            ("total_orders", "下单订单量", "COUNT(*)"),
            ("placed_aov", "下单客单价", "SUM(placed_gmv) / NULLIF(COUNT(*), 0)"),
        ],
    },
    "paid_gmv": {
        "formula": "支付确认成交额 = 支付订单量 × 支付客单价",
        "factors": [
            ("paid_orders_count", "支付订单量", "SUM(CASE WHEN total_payment_value > 0 THEN 1 ELSE 0 END)"),
            (
                "paid_aov",
                "支付客单价",
                "SUM(total_payment_value) / NULLIF(SUM(CASE WHEN total_payment_value > 0 THEN 1 ELSE 0 END), 0)",
            ),
        ],
    },
}


def _js_divergence_pair(p: float, q: float) -> float:
    """Compute symmetric Jensen-Shannon divergence contribution for a single positive pair (p, q)."""
    p_c = max(float(p), 1e-12)
    q_c = max(float(q), 1e-12)
    m = 0.5 * (p_c + q_c)
    return 0.5 * (p_c * math.log(p_c / m) + q_c * math.log(q_c / m))


def _binary_jsd(p: float, q: float) -> float:
    """Jensen-Shannon divergence between two Bernoulli probabilities p, q in [0, 1], scaled to [0, 1]."""
    p_c = min(max(float(p), 1e-9), 1.0 - 1e-9)
    q_c = min(max(float(q), 1e-9), 1.0 - 1e-9)
    jsd = _js_divergence_pair(p_c, q_c) + _js_divergence_pair(1.0 - p_c, 1.0 - q_c)
    return min(1.0, max(0.0, jsd / math.log(2.0)))


def compute_lmdi_decomposition(
    formula: str,
    factors: list[tuple[str, str, float, float]],
) -> dict[str, Any] | None:
    """Zero-residual LMDI-I logarithmic mean decomposition for Y = prod(X_k).

    Each factor tuple is (name, display_name, baseline_value, target_value).
    Returns None if any factor is non-positive (logarithm undefined).
    """
    if len(factors) < 2:
        return None
    if any(b <= 0.0 or t <= 0.0 for _, _, b, t in factors):
        return None

    y0 = math.prod(b for _, _, b, _ in factors)
    y1 = math.prod(t for _, _, _, t in factors)
    total_delta = y1 - y0

    if abs(total_delta) < 1e-12:
        log_mean = y0
    else:
        log_mean = total_delta / math.log(y1 / y0)

    factor_results: list[dict[str, Any]] = []
    contrib_sum = 0.0
    for fname, fdisp, b_val, t_val in factors:
        contrib = log_mean * math.log(t_val / b_val)
        contrib_sum += contrib
        delta_pct = round(((t_val - b_val) / b_val) * 100.0, 2) if b_val != 0 else None
        share_pct = round((contrib / total_delta) * 100.0, 2) if abs(total_delta) > 1e-12 else 0.0
        factor_results.append(
            {
                "name": fname,
                "display_name": fdisp,
                "baseline": b_val,
                "target": t_val,
                "delta": t_val - b_val,
                "delta_pct": delta_pct,
                "contribution": contrib,
                "contribution_share_pct": share_pct,
            }
        )

    residual = abs(contrib_sum - total_delta)
    return {
        "method": "LMDI-I",
        "evidence_level": "arithmetic_identity",
        "formula": formula,
        "baseline_product": y0,
        "target_product": y1,
        "total_delta": total_delta,
        "log_mean_weight": log_mean,
        "residual": residual,
        "is_exact": residual < 1e-6,
        "factors": factor_results,
    }


def _enrich_adtributor_scores(
    slices: list[dict[str, Any]],
    *,
    is_ratio: bool,
    scale: float = 1.0,
) -> list[dict[str, Any]]:
    """Compute Adtributor Explanatory Power (EP) and JSD Surprise score for each dimension slice."""
    if not slices:
        return []

    effect_key = "total_effect" if is_ratio else "delta"
    total_abs_effect = sum(abs(float(s.get(effect_key, 0.0))) for s in slices)
    base_sum = sum(max(0.0, float(s.get("baseline", 0.0))) for s in slices) if not is_ratio else 1.0
    tgt_sum = sum(max(0.0, float(s.get("target", 0.0))) for s in slices) if not is_ratio else 1.0

    raw_surprises: list[float] = []
    eps: list[float] = []

    for s in slices:
        eff = abs(float(s.get(effect_key, 0.0)))
        ep = (eff / total_abs_effect) if total_abs_effect > 1e-12 else 0.0
        eps.append(ep)

        if is_ratio:
            # Normalize rates into (0, 1) to measure genuine rate-shift surprise independent of slice size
            denom = scale if scale > 1.0 else 1.0
            r0 = float(s.get("baseline_ratio", 0.0)) / denom
            r1 = float(s.get("target_ratio", 0.0)) / denom
            if 0.0 <= r0 <= 1.0 and 0.0 <= r1 <= 1.0:
                rate_jsd = _binary_jsd(r0, r1)
            else:
                # Non-probability ratios (e.g., AOV): use symmetric relative log-shift
                rate_jsd = min(1.0, abs(math.log((abs(r1) + 1e-6) / (abs(r0) + 1e-6))))
            share_jsd = _binary_jsd(float(s.get("baseline_share", 0.0)), float(s.get("target_share", 0.0)))
            surprise = 0.75 * rate_jsd + 0.25 * share_jsd
        else:
            p = (max(0.0, float(s.get("baseline", 0.0))) / base_sum) if base_sum > 1e-12 else 0.0
            q = (max(0.0, float(s.get("target", 0.0))) / tgt_sum) if tgt_sum > 1e-12 else 0.0
            share_jsd = _binary_jsd(p, q)
            b_val = abs(float(s.get("baseline", 0.0)))
            t_val = abs(float(s.get("target", 0.0)))
            rel_shift = min(1.0, abs(t_val - b_val) / max(b_val, 1.0))
            surprise = 0.5 * share_jsd + 0.5 * rel_shift

        raw_surprises.append(surprise)

    max_surprise = max(raw_surprises) if raw_surprises else 1.0
    for s, ep, raw_sur in zip(slices, eps, raw_surprises):
        norm_sur = (raw_sur / max_surprise) if max_surprise > 1e-12 else 0.0
        adt_score = 0.5 * norm_sur + 0.5 * ep
        s["explanatory_power"] = round(ep, 4)
        s["surprise_score"] = round(raw_sur, 6)
        s["adtributor_score"] = round(adt_score, 4)

    return sorted(slices, key=lambda x: x["adtributor_score"], reverse=True)


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _quote_table(table_ref: str) -> str:
    parts = [p.strip() for p in table_ref.split(".") if p.strip()]
    return ".".join(_quote_ident(p) for p in parts)


def _period_predicate(date_col: str, period: str) -> str:
    qcol = _quote_ident(date_col)
    if ".." in period:
        start, end = [p.strip() for p in period.split("..", 1)]
        return f"CAST({qcol} AS DATE) BETWEEN DATE '{start}' AND DATE '{end}'"
    if len(period) == 7 and period[4] == "-":
        return f"STRFTIME(CAST({qcol} AS TIMESTAMP), '%Y-%m') = '{period}'"
    return f"CAST({qcol} AS VARCHAR) LIKE '{period}%'"


def _unwrap_nullif(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Nullif):
        return node.this
    if isinstance(node, exp.Coalesce) and node.this is not None:
        return node.this
    return node


def _extract_ratio_components(
    sql_expression: str,
    metric: dict[str, Any] | None = None,
) -> tuple[str, str, float] | None:
    """Extract (numerator_sql, denominator_sql, scale) from metric metadata or SQL AST."""
    if metric:
        num_meta = metric.get("numerator_expression")
        den_meta = metric.get("denominator_expression")
        if num_meta and den_meta:
            scale = float(metric.get("scale", 1.0))
            return str(num_meta), str(den_meta), scale

    try:
        tree = sqlglot.parse_one(sql_expression, read="duckdb")
    except sqlglot.errors.ParseError:
        return None

    scale = 1.0
    node: exp.Expression = tree
    while isinstance(node, exp.Paren):
        node = node.this

    # Handle CAST(... AS DOUBLE) etc.
    if isinstance(node, exp.Cast):
        node = node.this
        while isinstance(node, exp.Paren):
            node = node.this

    # Handle scale * (num / den) or (num / den) * scale
    if isinstance(node, exp.Mul):
        left, right = node.this, node.expression
        if isinstance(left, exp.Literal) and left.is_number:
            scale *= float(left.this)
            node = right
        elif isinstance(right, exp.Literal) and right.is_number:
            scale *= float(right.this)
            node = left
        while isinstance(node, exp.Paren):
            node = node.this

    if isinstance(node, exp.Div):
        num_node = node.this
        den_node = _unwrap_nullif(node.expression)
        # Check if numerator has a leading constant multiplier: 100.0 * SUM(x)
        if isinstance(num_node, exp.Mul):
            if isinstance(num_node.this, exp.Literal) and num_node.this.is_number:
                scale *= float(num_node.this.this)
                num_node = num_node.expression
            elif isinstance(num_node.expression, exp.Literal) and num_node.expression.is_number:
                scale *= float(num_node.expression.this)
                num_node = num_node.this
        return num_node.sql(dialect="duckdb"), den_node.sql(dialect="duckdb"), scale

    if isinstance(node, exp.Avg):
        inner = node.this.sql(dialect="duckdb")
        return f"SUM({inner})", f"COUNT({inner})", scale

    return None


def _discover_columns(
    con: duckdb.DuckDBPyConnection,
    table_ref: str,
) -> list[tuple[str, str]]:
    table_only = table_ref.split(".")[-1]
    schema_only = table_ref.split(".")[0] if "." in table_ref else "main"
    return con.execute(
        """
        SELECT column_name, data_type
        FROM information_schema.columns
        WHERE table_schema = ? AND table_name = ?
        ORDER BY ordinal_position
        """,
        [schema_only, table_only],
    ).fetchall()


def _resolve_date_column(
    cols: list[tuple[str, str]],
    explicit_date_col: str | None,
) -> str | None:
    if explicit_date_col:
        return explicit_date_col
    for cname, dtype in cols:
        base_type = dtype.upper().split("(")[0].strip()
        if base_type in TEMPORAL_TYPES:
            return cname
    return None


def _resolve_dimensions(
    con: duckdb.DuckDBPyConnection,
    qtable: str,
    cols: list[tuple[str, str]],
    date_col: str,
    metric: dict[str, Any],
    explicit_dims: list[str] | None,
) -> list[str]:
    if explicit_dims:
        return [d for d in explicit_dims if d != date_col]
    configured = metric.get("drill_down_dimensions") or []
    if configured:
        return [d for d in configured if d != date_col]

    # Auto-discover low/medium cardinality text columns from DuckDB metadata
    discovered: list[str] = []
    for cname, dtype in cols:
        if cname == date_col:
            continue
        base_type = dtype.upper().split("(")[0].strip()
        if base_type not in TEXT_TYPES:
            continue
        try:
            qcol = _quote_ident(cname)
            dc = con.execute(
                f"SELECT COUNT(DISTINCT {qcol}) FROM {qtable} WHERE {qcol} IS NOT NULL"
            ).fetchone()[0]
            if 2 <= int(dc) <= 50:
                discovered.append(cname)
        except duckdb.Error:
            continue
        if len(discovered) >= 5:
            break
    return discovered


def _run_additive_attribution(
    con: duckdb.DuckDBPyConnection,
    qtable: str,
    sql_expr: str,
    extra_filter: str,
    base_pred: str,
    tgt_pred: str,
    dimensions: list[str],
    top_k: int,
) -> dict[str, Any]:
    base_row = con.execute(
        f"SELECT ({sql_expr}) FROM {qtable} WHERE {extra_filter} AND {base_pred}"
    ).fetchone()
    tgt_row = con.execute(
        f"SELECT ({sql_expr}) FROM {qtable} WHERE {extra_filter} AND {tgt_pred}"
    ).fetchone()

    baseline_val = float(base_row[0]) if base_row and base_row[0] is not None else 0.0
    target_val = float(tgt_row[0]) if tgt_row and tgt_row[0] is not None else 0.0
    total_delta = target_val - baseline_val

    dim_drivers: dict[str, list[dict[str, Any]]] = {}
    adtributor_drivers: dict[str, list[dict[str, Any]]] = {}
    dim_summaries: list[dict[str, Any]] = []

    for dim in dimensions:
        qdim = _quote_ident(dim)
        sql = f"""
            WITH base AS (
                SELECT COALESCE(CAST({qdim} AS VARCHAR), '(null)') AS dim_val, ({sql_expr}) AS val
                FROM {qtable}
                WHERE {extra_filter} AND {base_pred}
                GROUP BY 1
            ),
            tgt AS (
                SELECT COALESCE(CAST({qdim} AS VARCHAR), '(null)') AS dim_val, ({sql_expr}) AS val
                FROM {qtable}
                WHERE {extra_filter} AND {tgt_pred}
                GROUP BY 1
            )
            SELECT
                COALESCE(t.dim_val, b.dim_val) AS dim_val,
                COALESCE(b.val, 0.0) AS baseline_val,
                COALESCE(t.val, 0.0) AS target_val,
                COALESCE(t.val, 0.0) - COALESCE(b.val, 0.0) AS delta
            FROM base b
            FULL OUTER JOIN tgt t ON b.dim_val = t.dim_val
            ORDER BY ABS(COALESCE(t.val, 0.0) - COALESCE(b.val, 0.0)) DESC
        """
        try:
            rows = con.execute(sql).fetchall()
        except duckdb.Error:
            continue

        all_slices: list[dict[str, Any]] = []
        slice_delta_sum = 0.0
        for r in rows:
            b_v = float(r[1] or 0.0)
            t_v = float(r[2] or 0.0)
            d_v = t_v - b_v
            slice_delta_sum += d_v
            contrib = round((d_v / total_delta) * 100.0, 4) if total_delta != 0 else 0.0
            all_slices.append(
                {
                    "value": str(r[0]),
                    "baseline": b_v,
                    "target": t_v,
                    "delta": d_v,
                    "contribution_pct": contrib,
                }
            )

        adt_ranked = _enrich_adtributor_scores(all_slices, is_ratio=False)
        dim_drivers[dim] = all_slices[: max(1, int(top_k))]
        adtributor_drivers[dim] = adt_ranked[: max(1, int(top_k))]
        max_abs = max((abs(s["delta"]) for s in all_slices), default=0.0)
        max_adt = max((s["adtributor_score"] for s in all_slices), default=0.0)
        top_slice = all_slices[0] if all_slices else None
        dim_summaries.append(
            {
                "dimension": dim,
                "evidence_level": "statistical_association",
                "slice_count": len(all_slices),
                "max_abs_delta": max_abs,
                "max_adtributor_score": max_adt,
                "slice_delta_sum": slice_delta_sum,
                "conservation_diff": abs(slice_delta_sum - total_delta),
                "top_driver": top_slice,
                "adtributor_top_driver": adt_ranked[0] if adt_ranked else None,
            }
        )

    dim_summaries.sort(key=lambda item: item["max_abs_delta"], reverse=True)
    return {
        "metric_type": "additive",
        "baseline_value": baseline_val,
        "target_value": target_val,
        "delta": total_delta,
        "delta_pct": round((total_delta / baseline_val) * 100.0, 2) if baseline_val != 0 else None,
        "dimension_drivers": dim_drivers,
        "adtributor_drivers": adtributor_drivers,
        "dimension_ranking": dim_summaries,
    }


def _run_ratio_attribution(
    con: duckdb.DuckDBPyConnection,
    qtable: str,
    num_expr: str,
    den_expr: str,
    scale: float,
    extra_filter: str,
    base_pred: str,
    tgt_pred: str,
    dimensions: list[str],
    top_k: int,
) -> dict[str, Any]:
    base_row = con.execute(
        f"SELECT ({num_expr}), ({den_expr}) FROM {qtable} WHERE {extra_filter} AND {base_pred}"
    ).fetchone()
    tgt_row = con.execute(
        f"SELECT ({num_expr}), ({den_expr}) FROM {qtable} WHERE {extra_filter} AND {tgt_pred}"
    ).fetchone()

    n0 = float(base_row[0]) if base_row and base_row[0] is not None else 0.0
    d0 = float(base_row[1]) if base_row and base_row[1] is not None else 0.0
    n1 = float(tgt_row[0]) if tgt_row and tgt_row[0] is not None else 0.0
    d1 = float(tgt_row[1]) if tgt_row and tgt_row[1] is not None else 0.0

    r0 = scale * (n0 / d0) if d0 != 0 else 0.0
    r1 = scale * (n1 / d1) if d1 != 0 else 0.0
    total_delta = r1 - r0

    # Exact symmetric (Bennet/Shapley) numerator vs denominator effect
    if d0 != 0 and d1 != 0:
        numerator_effect = scale * 0.5 * (1.0 / d0 + 1.0 / d1) * (n1 - n0)
        denominator_effect = scale * 0.5 * (n0 + n1) * (1.0 / d1 - 1.0 / d0)
    else:
        numerator_effect = total_delta
        denominator_effect = 0.0

    dim_drivers: dict[str, list[dict[str, Any]]] = {}
    adtributor_drivers: dict[str, list[dict[str, Any]]] = {}
    dim_summaries: list[dict[str, Any]] = []

    for dim in dimensions:
        qdim = _quote_ident(dim)
        sql = f"""
            WITH base AS (
                SELECT
                    COALESCE(CAST({qdim} AS VARCHAR), '(null)') AS dim_val,
                    ({num_expr}) AS num_val,
                    ({den_expr}) AS den_val
                FROM {qtable}
                WHERE {extra_filter} AND {base_pred}
                GROUP BY 1
            ),
            tgt AS (
                SELECT
                    COALESCE(CAST({qdim} AS VARCHAR), '(null)') AS dim_val,
                    ({num_expr}) AS num_val,
                    ({den_expr}) AS den_val
                FROM {qtable}
                WHERE {extra_filter} AND {tgt_pred}
                GROUP BY 1
            )
            SELECT
                COALESCE(t.dim_val, b.dim_val) AS dim_val,
                COALESCE(b.num_val, 0.0) AS n0,
                COALESCE(b.den_val, 0.0) AS d0,
                COALESCE(t.num_val, 0.0) AS n1,
                COALESCE(t.den_val, 0.0) AS d1
            FROM base b
            FULL OUTER JOIN tgt t ON b.dim_val = t.dim_val
        """
        try:
            rows = con.execute(sql).fetchall()
        except duckdb.Error:
            continue

        all_slices: list[dict[str, Any]] = []
        sum_rate_eff = 0.0
        sum_mix_eff = 0.0
        sum_total_eff = 0.0

        for r in rows:
            sn0 = float(r[1] or 0.0)
            sd0 = float(r[2] or 0.0)
            sn1 = float(r[3] or 0.0)
            sd1 = float(r[4] or 0.0)

            w0 = (sd0 / d0) if d0 != 0 else 0.0
            w1 = (sd1 / d1) if d1 != 0 else 0.0

            if sd0 != 0 and sd1 != 0:
                sr0 = scale * (sn0 / sd0)
                sr1 = scale * (sn1 / sd1)
                rate_eff = 0.5 * (w0 + w1) * (sr1 - sr0)
                mix_eff = (w1 - w0) * 0.5 * (sr0 + sr1)
            elif sd1 != 0:
                sr0 = 0.0
                sr1 = scale * (sn1 / sd1)
                rate_eff = 0.0
                mix_eff = w1 * sr1
            elif sd0 != 0:
                sr0 = scale * (sn0 / sd0)
                sr1 = 0.0
                rate_eff = 0.0
                mix_eff = -w0 * sr0
            else:
                sr0 = 0.0
                sr1 = 0.0
                rate_eff = 0.0
                mix_eff = 0.0

            tot_eff = rate_eff + mix_eff
            sum_rate_eff += rate_eff
            sum_mix_eff += mix_eff
            sum_total_eff += tot_eff

            contrib = round((tot_eff / total_delta) * 100.0, 4) if total_delta != 0 else 0.0
            all_slices.append(
                {
                    "value": str(r[0]),
                    "baseline_ratio": sr0,
                    "target_ratio": sr1,
                    "baseline_share": w0,
                    "target_share": w1,
                    "baseline_numerator": sn0,
                    "baseline_denominator": sd0,
                    "target_numerator": sn1,
                    "target_denominator": sd1,
                    "rate_effect": rate_eff,
                    "mix_shift_effect": mix_eff,
                    "total_effect": tot_eff,
                    "contribution_pct": contrib,
                }
            )

        all_slices.sort(key=lambda item: abs(item["total_effect"]), reverse=True)
        adt_ranked = _enrich_adtributor_scores(all_slices, is_ratio=True, scale=scale)
        dim_drivers[dim] = all_slices[: max(1, int(top_k))]
        adtributor_drivers[dim] = adt_ranked[: max(1, int(top_k))]
        max_abs = max((abs(s["total_effect"]) for s in all_slices), default=0.0)
        max_adt = max((s["adtributor_score"] for s in all_slices), default=0.0)
        dim_summaries.append(
            {
                "dimension": dim,
                "evidence_level": "statistical_association",
                "slice_count": len(all_slices),
                "max_abs_effect": max_abs,
                "max_adtributor_score": max_adt,
                "total_rate_effect": sum_rate_eff,
                "total_mix_shift_effect": sum_mix_eff,
                "slice_effect_sum": sum_total_eff,
                "conservation_diff": abs(sum_total_eff - total_delta),
                "top_driver": all_slices[0] if all_slices else None,
                "adtributor_top_driver": adt_ranked[0] if adt_ranked else None,
            }
        )

    dim_summaries.sort(key=lambda item: item["max_abs_effect"], reverse=True)
    return {
        "metric_type": "ratio",
        "baseline_value": r0,
        "target_value": r1,
        "delta": total_delta,
        "delta_pct": round((total_delta / r0) * 100.0, 2) if r0 != 0 else None,
        "numerator_baseline": n0,
        "numerator_target": n1,
        "denominator_baseline": d0,
        "denominator_target": d1,
        "numerator_effect": numerator_effect,
        "denominator_effect": denominator_effect,
        "dimension_drivers": dim_drivers,
        "adtributor_drivers": adtributor_drivers,
        "dimension_ranking": dim_summaries,
    }


def _run_lmdi_if_applicable(
    con: duckdb.DuckDBPyConnection,
    metric_name: str,
    qtable: str,
    extra_filter: str,
    base_pred: str,
    tgt_pred: str,
    baseline_val: float,
    target_val: float,
) -> dict[str, Any] | None:
    """Compute LMDI-I zero-residual decomposition if metric has a registered multiplicative identity."""
    spec = MULTIPLICATIVE_IDENTITIES.get(metric_name)
    if not spec:
        return None
    factor_tuples: list[tuple[str, str, float, float]] = []
    for fname, fdisp, fexpr in spec["factors"]:
        try:
            b_row = con.execute(
                f"SELECT ({fexpr}) FROM {qtable} WHERE {extra_filter} AND {base_pred}"
            ).fetchone()
            t_row = con.execute(
                f"SELECT ({fexpr}) FROM {qtable} WHERE {extra_filter} AND {tgt_pred}"
            ).fetchone()
            b_v = float(b_row[0]) if b_row and b_row[0] is not None else 0.0
            t_v = float(t_row[0]) if t_row and t_row[0] is not None else 0.0
        except duckdb.Error:
            return None
        factor_tuples.append((fname, fdisp, b_v, t_v))

    lmdi = compute_lmdi_decomposition(spec["formula"], factor_tuples)
    if lmdi is None:
        return None
    # Guard: ensure the product matches the metric values within tiny floating tolerance
    scale_ref = max(abs(baseline_val), abs(target_val), 1.0)
    if abs(lmdi["baseline_product"] - baseline_val) / scale_ref > 1e-3:
        return None
    if abs(lmdi["target_product"] - target_val) / scale_ref > 1e-3:
        return None
    return lmdi


def _build_conclusion(
    metric_name: str,
    baseline_period: str,
    target_period: str,
    result: dict[str, Any],
) -> str:
    b_val = result["baseline_value"]
    t_val = result["target_value"]
    delta = result["delta"]
    direction = "上升" if delta > 0 else ("下降" if delta < 0 else "持平")
    pct_str = f" ({result['delta_pct']:+.2f}%)" if result.get("delta_pct") is not None else ""

    lines = [
        f"指标 {metric_name} 从 {baseline_period} ({b_val:.4f}) 到 {target_period} ({t_val:.4f}) "
        f"{direction} {delta:+.4f}{pct_str}。"
    ]

    lmdi = result.get("identity_decomposition")
    if lmdi and lmdi.get("factors"):
        factor_parts = [
            f"{f['display_name']}贡献 {f['contribution']:+.2f}（占比 {f['contribution_share_pct']:.1f}%）"
            for f in lmdi["factors"]
        ]
        lines.append(f"【一级证据·LMDI无残差恒等拆解】{lmdi['formula']}：" + "，".join(factor_parts) + "。")
    elif result["metric_type"] == "ratio":
        lines.append(
            f"【一级证据·分子分母恒等拆解】分子效应 {result['numerator_effect']:+.4f}，分母效应 {result['denominator_effect']:+.4f}。"
        )

    ranking = result.get("dimension_ranking") or []
    if ranking:
        top_dim = ranking[0]
        dim_name = top_dim["dimension"]
        top_slice = top_dim.get("top_driver")
        if top_slice:
            if result["metric_type"] == "additive":
                lines.append(
                    f"【二级证据·多维统计关联】影响最大维度为 {dim_name}，其中切片 '{top_slice['value']}' 变化 {top_slice['delta']:+.4f}"
                    f"（贡献率 {top_slice['contribution_pct']:.2f}%）。"
                )
            else:
                lines.append(
                    f"【二级证据·多维统计关联】影响最大维度为 {dim_name}，其中切片 '{top_slice['value']}' 总影响 {top_slice['total_effect']:+.4f}"
                    f"（组内率变化 {top_slice['rate_effect']:+.4f}，结构占比偏移 {top_slice['mix_shift_effect']:+.4f}，"
                    f"贡献率 {top_slice['contribution_pct']:.2f}%）。"
                )
    return " ".join(lines)


def run_attribution(
    config: WarehouseConfig,
    metric_name: str,
    baseline_period: str,
    target_period: str,
    dimensions: list[str] | None = None,
    date_column: str | None = None,
    top_k: int = 5,
) -> dict[str, Any]:
    """Run generic multi-dimensional variance attribution for additive or ratio metrics."""
    store = MetricsStore(config)
    all_metrics = store.list_metrics()
    matches = [m for m in all_metrics if m.get("name") == metric_name]
    if not matches:
        return {
            "status": "error",
            "error": f"Metric '{metric_name}' not found in semantic dictionary.",
            "available_metrics": [m.get("name") for m in all_metrics],
        }

    metric = matches[0]
    db_path = Path(config.duckdb_path)
    if not db_path.exists():
        return {"status": "error", "error": f"DuckDB file not found: {db_path}"}

    base_table = metric["base_table"]
    sql_expr = metric["sql_expression"]
    extra_filter = f"({metric['filter_condition']})" if metric.get("filter_condition") else "1=1"
    qtable = _quote_table(base_table)
    metric_type = str(metric.get("metric_type", "additive")).lower()

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        cols = _discover_columns(con, base_table)
        resolved_date_col = _resolve_date_column(cols, date_column)
        if not resolved_date_col:
            return {
                "status": "unsupported",
                "metric": metric_name,
                "reason": f"No date/timestamp column found on '{base_table}'. Pass date_column explicitly.",
            }

        resolved_dims = _resolve_dimensions(
            con=con,
            qtable=qtable,
            cols=cols,
            date_col=resolved_date_col,
            metric=metric,
            explicit_dims=dimensions,
        )

        base_pred = _period_predicate(resolved_date_col, baseline_period)
        tgt_pred = _period_predicate(resolved_date_col, target_period)

        if metric_type == "ratio":
            ratio_parts = _extract_ratio_components(sql_expr, metric)
            if ratio_parts is not None:
                num_expr, den_expr, scale = ratio_parts
                core = _run_ratio_attribution(
                    con=con,
                    qtable=qtable,
                    num_expr=num_expr,
                    den_expr=den_expr,
                    scale=scale,
                    extra_filter=extra_filter,
                    base_pred=base_pred,
                    tgt_pred=tgt_pred,
                    dimensions=resolved_dims,
                    top_k=top_k,
                )
            else:
                core = _run_additive_attribution(
                    con=con,
                    qtable=qtable,
                    sql_expr=sql_expr,
                    extra_filter=extra_filter,
                    base_pred=base_pred,
                    tgt_pred=tgt_pred,
                    dimensions=resolved_dims,
                    top_k=top_k,
                )
        else:
            core = _run_additive_attribution(
                con=con,
                qtable=qtable,
                sql_expr=sql_expr,
                extra_filter=extra_filter,
                base_pred=base_pred,
                tgt_pred=tgt_pred,
                dimensions=resolved_dims,
                top_k=top_k,
            )

        lmdi = _run_lmdi_if_applicable(
            con=con,
            metric_name=metric_name,
            qtable=qtable,
            extra_filter=extra_filter,
            base_pred=base_pred,
            tgt_pred=tgt_pred,
            baseline_val=core["baseline_value"],
            target_val=core["target_value"],
        )
        if lmdi is not None:
            core["identity_decomposition"] = lmdi

        evidence_tiers = {
            "tier_1_arithmetic_identity": (
                "LMDI-I 无残差乘法恒等拆解"
                if lmdi is not None
                else ("Bennet/Shapley 分子分母恒等拆解" if core["metric_type"] == "ratio" else "累加型维度求和守恒")
            ),
            "tier_2_statistical_association": "Adtributor（JSD 意外度 × 解释力 EP）多维切片综合排序",
        }
        core["evidence_tiers"] = evidence_tiers

        conclusion = _build_conclusion(metric_name, baseline_period, target_period, core)
        return {
            "status": "ok",
            "metric": metric_name,
            "base_table": base_table,
            "date_column": resolved_date_col,
            "baseline_period": baseline_period,
            "target_period": target_period,
            "conclusion": conclusion,
            **core,
        }
    finally:
        con.close()


# Register as the active attribution handler for mcp_server/attribution.py
register_attribution_handler(run_attribution)
