"""Generic metric attribution interface and baseline variance decomposition."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

import duckdb

from mcp_server.config import WarehouseConfig
from mcp_server.metrics_store import MetricsStore


class AttributionHandler(Protocol):
    """Protocol for pluggable attribution engines."""

    def __call__(
        self,
        config: WarehouseConfig,
        metric_name: str,
        baseline_period: str,
        target_period: str,
        dimensions: list[str] | None = None,
        date_column: str | None = None,
        top_k: int = 5,
    ) -> dict[str, Any]: ...


_CUSTOM_HANDLER: AttributionHandler | None = None


def register_attribution_handler(handler: AttributionHandler | None) -> None:
    """Allow an external attribution module to plug into the MCP server."""
    global _CUSTOM_HANDLER
    _CUSTOM_HANDLER = handler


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


def run_metric_attribution(
    config: WarehouseConfig,
    metric_name: str,
    baseline_period: str,
    target_period: str,
    dimensions: list[str] | None = None,
    date_column: str | None = None,
    top_k: int = 5,
) -> dict[str, Any]:
    """Delegate to a registered attribution handler or run generic dimensional delta attribution."""
    if _CUSTOM_HANDLER is not None:
        return _CUSTOM_HANDLER(
            config=config,
            metric_name=metric_name,
            baseline_period=baseline_period,
            target_period=target_period,
            dimensions=dimensions,
            date_column=date_column,
            top_k=top_k,
        )

    store = MetricsStore(config)
    matches = [m for m in store.list_metrics() if m.get("name") == metric_name]
    if not matches:
        return {
            "status": "error",
            "error": f"Metric '{metric_name}' not found in semantic dictionary.",
            "available_metrics": [m.get("name") for m in store.list_metrics()],
        }

    metric = matches[0]
    db_path = Path(config.duckdb_path)
    if not db_path.exists():
        return {"status": "error", "error": f"DuckDB file not found: {db_path}"}

    base_table = metric["base_table"]
    sql_expr = metric["sql_expression"]
    extra_filter = f"({metric['filter_condition']})" if metric.get("filter_condition") else "1=1"
    qtable = _quote_table(base_table)

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        # Resolve date column dynamically if not provided
        resolved_date_col = date_column
        if not resolved_date_col:
            table_only = base_table.split(".")[-1]
            schema_only = base_table.split(".")[0] if "." in base_table else "main"
            cols = con.execute(
                """
                SELECT column_name, data_type
                FROM information_schema.columns
                WHERE table_schema = ? AND table_name = ?
                ORDER BY ordinal_position
                """,
                [schema_only, table_only],
            ).fetchall()
            for cname, dtype in cols:
                if dtype.upper().split("(")[0] in {"DATE", "TIMESTAMP", "TIMESTAMPTZ", "DATETIME"}:
                    resolved_date_col = cname
                    break

        if not resolved_date_col:
            return {
                "status": "unsupported",
                "metric": metric_name,
                "reason": f"No date/timestamp column found on '{base_table}'. Pass date_column explicitly.",
            }

        base_pred = _period_predicate(resolved_date_col, baseline_period)
        tgt_pred = _period_predicate(resolved_date_col, target_period)

        base_val_row = con.execute(
            f"SELECT ({sql_expr}) FROM {qtable} WHERE {extra_filter} AND {base_pred}"
        ).fetchone()
        tgt_val_row = con.execute(
            f"SELECT ({sql_expr}) FROM {qtable} WHERE {extra_filter} AND {tgt_pred}"
        ).fetchone()

        baseline_val = float(base_val_row[0]) if base_val_row and base_val_row[0] is not None else 0.0
        target_val = float(tgt_val_row[0]) if tgt_val_row and tgt_val_row[0] is not None else 0.0
        total_delta = target_val - baseline_val

        candidate_dims = dimensions or metric.get("drill_down_dimensions") or []
        dim_breakdowns: dict[str, list[dict[str, Any]]] = {}

        for dim in candidate_dims:
            if dim == resolved_date_col:
                continue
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
                    COALESCE(b.val, 0) AS baseline_val,
                    COALESCE(t.val, 0) AS target_val,
                    COALESCE(t.val, 0) - COALESCE(b.val, 0) AS delta
                FROM base b
                FULL OUTER JOIN tgt t ON b.dim_val = t.dim_val
                ORDER BY ABS(COALESCE(t.val, 0) - COALESCE(b.val, 0)) DESC
                LIMIT {int(top_k)}
            """
            try:
                rows = con.execute(sql).fetchall()
                dim_breakdowns[dim] = [
                    {
                        "value": r[0],
                        "baseline": float(r[1]),
                        "target": float(r[2]),
                        "delta": float(r[3]),
                        "contribution_pct": round((float(r[3]) / total_delta) * 100, 2)
                        if total_delta != 0
                        else 0.0,
                    }
                    for r in rows
                ]
            except duckdb.Error:
                continue

        return {
            "status": "ok",
            "metric": metric_name,
            "base_table": base_table,
            "date_column": resolved_date_col,
            "baseline_period": baseline_period,
            "target_period": target_period,
            "baseline_value": baseline_val,
            "target_value": target_val,
            "delta": total_delta,
            "delta_pct": round((total_delta / baseline_val) * 100, 2) if baseline_val != 0 else None,
            "dimension_drivers": dim_breakdowns,
        }
    finally:
        con.close()
