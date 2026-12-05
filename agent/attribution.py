"""Generic multi-dimensional variance attribution engine for additive and ratio metrics."""

from __future__ import annotations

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

        dim_drivers[dim] = all_slices[: max(1, int(top_k))]
        max_abs = max((abs(s["delta"]) for s in all_slices), default=0.0)
        top_slice = all_slices[0] if all_slices else None
        dim_summaries.append(
            {
                "dimension": dim,
                "slice_count": len(all_slices),
                "max_abs_delta": max_abs,
                "slice_delta_sum": slice_delta_sum,
                "conservation_diff": abs(slice_delta_sum - total_delta),
                "top_driver": top_slice,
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
        dim_drivers[dim] = all_slices[: max(1, int(top_k))]
        max_abs = max((abs(s["total_effect"]) for s in all_slices), default=0.0)
        dim_summaries.append(
            {
                "dimension": dim,
                "slice_count": len(all_slices),
                "max_abs_effect": max_abs,
                "total_rate_effect": sum_rate_eff,
                "total_mix_shift_effect": sum_mix_eff,
                "slice_effect_sum": sum_total_eff,
                "conservation_diff": abs(sum_total_eff - total_delta),
                "top_driver": all_slices[0] if all_slices else None,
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
        "dimension_ranking": dim_summaries,
    }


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

    if result["metric_type"] == "ratio":
        lines.append(
            f"整体拆解：分子效应 {result['numerator_effect']:+.4f}，分母效应 {result['denominator_effect']:+.4f}。"
        )

    ranking = result.get("dimension_ranking") or []
    if ranking:
        top_dim = ranking[0]
        dim_name = top_dim["dimension"]
        top_slice = top_dim.get("top_driver")
        if top_slice:
            if result["metric_type"] == "additive":
                lines.append(
                    f"影响最大维度为 {dim_name}，其中切片 '{top_slice['value']}' 变化 {top_slice['delta']:+.4f}"
                    f"（贡献率 {top_slice['contribution_pct']:.2f}%）。"
                )
            else:
                lines.append(
                    f"影响最大维度为 {dim_name}，其中切片 '{top_slice['value']}' 总影响 {top_slice['total_effect']:+.4f}"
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
