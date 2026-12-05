"""Read-only query diagnostic sampling and bounded retry engine."""

from __future__ import annotations

import traceback
from pathlib import Path
from typing import Any, Callable

import duckdb
import sqlglot
from sqlglot import exp

from mcp_server.config import WarehouseConfig
from mcp_server.guardrails import validate_and_rewrite_sql

TEMPORAL_TYPES = {"DATE", "TIMESTAMP", "TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE", "DATETIME"}
STRING_TYPES = {"VARCHAR", "TEXT", "STRING", "CHAR", "BPCHAR", "BOOLEAN"}

RegenerateFn = Callable[[str, int, dict[str, Any]], str]


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _serialize_value(val: Any) -> Any:
    if val is None or isinstance(val, (str, int, float, bool)):
        return val
    return str(val)


def _extract_query_targets(sql: str) -> tuple[list[str], list[str]]:
    """Extract referenced table names and column names from SQL via sqlglot."""
    tables: list[str] = []
    columns: list[str] = []
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.ParseError:
        return tables, columns

    for tbl in tree.find_all(exp.Table):
        full = f"{tbl.db}.{tbl.name}" if tbl.db else tbl.name
        if full and full not in tables:
            tables.append(full)

    for col in tree.find_all(exp.Column):
        if col.name and col.name != "*" and col.name not in columns:
            columns.append(col.name)

    return tables, columns


def diagnose_query_issue(
    con: duckdb.DuckDBPyConnection,
    sql: str,
    *,
    error_message: str | None = None,
    error_traceback: str | None = None,
    is_empty_result: bool = False,
    max_enum_samples: int = 15,
) -> dict[str, Any]:
    """Sample real enum values, date ranges, and schema info for tables referenced by a failing/empty query."""
    all_tables_rows = con.execute(
        """
        SELECT table_schema, table_name
        FROM information_schema.tables
        WHERE table_schema NOT IN ('information_schema', 'pg_catalog')
        ORDER BY table_schema, table_name
        """
    ).fetchall()
    available_tables = [
        f"{s}.{t}" if s != "main" else t for s, t in all_tables_rows
    ]

    ref_tables, ref_columns = _extract_query_targets(sql)
    ref_columns_lower = {c.lower() for c in ref_columns}

    # Resolve referenced tables against available tables
    matched_tables: list[tuple[str, str, str]] = []
    for s, t in all_tables_rows:
        full = f"{s}.{t}" if s != "main" else t
        if any(rt.lower() in {full.lower(), t.lower()} for rt in ref_tables):
            matched_tables.append((s, t, full))

    # If no table matched (e.g. parse error or misspelled table), inspect up to 3 tables
    if not matched_tables and all_tables_rows:
        for s, t in all_tables_rows[:3]:
            full = f"{s}.{t}" if s != "main" else t
            matched_tables.append((s, t, full))

    table_diagnostics: dict[str, Any] = {}
    for schema_name, table_name, full_name in matched_tables:
        qtable = f"{_quote_ident(schema_name)}.{_quote_ident(table_name)}"
        cols = con.execute(
            """
            SELECT column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = ? AND table_name = ?
            ORDER BY ordinal_position
            """,
            [schema_name, table_name],
        ).fetchall()

        col_list = [{"name": c, "type": dt} for c, dt in cols]
        date_ranges: dict[str, dict[str, Any]] = {}
        enum_samples: dict[str, list[Any]] = {}

        for col_name, data_type in cols:
            base_type = data_type.upper().split("(")[0].strip()
            qcol = _quote_ident(col_name)

            if base_type in TEMPORAL_TYPES:
                try:
                    min_v, max_v = con.execute(
                        f"SELECT MIN({qcol})::VARCHAR, MAX({qcol})::VARCHAR FROM {qtable}"
                    ).fetchone()
                    date_ranges[col_name] = {"min": min_v, "max": max_v}
                except duckdb.Error:
                    pass

            # Sample enum values for referenced columns or low-cardinality string columns
            is_ref = col_name.lower() in ref_columns_lower
            if base_type in STRING_TYPES and (is_ref or len(enum_samples) < 5):
                try:
                    dc = con.execute(
                        f"SELECT COUNT(DISTINCT {qcol}) FROM {qtable} WHERE {qcol} IS NOT NULL"
                    ).fetchone()[0]
                    if 1 <= dc <= max_enum_samples or is_ref:
                        vals = [
                            _serialize_value(r[0])
                            for r in con.execute(
                                f"SELECT DISTINCT {qcol} FROM {qtable} "
                                f"WHERE {qcol} IS NOT NULL ORDER BY 1 LIMIT ?",
                                [max_enum_samples],
                            ).fetchall()
                        ]
                        enum_samples[col_name] = vals
                except duckdb.Error:
                    pass

        table_diagnostics[full_name] = {
            "columns": col_list,
            "date_ranges": date_ranges,
            "enum_samples": enum_samples,
        }

    # Build structured correction prompt
    lines: list[str] = []
    if error_message:
        lines.append(f"SQL execution failed with error: {error_message}")
    elif is_empty_result:
        lines.append("SQL query returned 0 rows (unexpected empty result set).")

    lines.append(f"Original SQL:\n{sql}")
    lines.append(f"Available tables in warehouse: {', '.join(available_tables)}")

    for tbl, diag in table_diagnostics.items():
        col_summary = ", ".join(f"{c['name']} ({c['type']})" for c in diag["columns"])
        lines.append(f"\nTable '{tbl}' columns: {col_summary}")
        if diag["date_ranges"]:
            lines.append(f"Date ranges for '{tbl}': {diag['date_ranges']}")
        if diag["enum_samples"]:
            lines.append(f"Sample enum values for '{tbl}': {diag['enum_samples']}")

    lines.append(
        "\nPlease regenerate a corrected read-only DuckDB SELECT query using valid table/column names, "
        "exact enum values, and dates within the observed ranges."
    )
    correction_prompt = "\n".join(lines)

    return {
        "available_tables": available_tables,
        "referenced_tables": ref_tables,
        "referenced_columns": ref_columns,
        "table_diagnostics": table_diagnostics,
        "error_message": error_message,
        "error_traceback": error_traceback,
        "is_empty_result": is_empty_result,
        "correction_prompt": correction_prompt,
    }


def execute_with_retry(
    sql: str,
    config: WarehouseConfig,
    *,
    regenerate_fn: RegenerateFn | None = None,
    treat_empty_as_anomaly: bool = False,
    max_retries: int | None = None,
) -> dict[str, Any]:
    """Execute a read-only SQL query with guardrails, diagnostic sampling, and bounded retries (max 2)."""
    effective_max_retries = config.max_retries if max_retries is None else max_retries
    effective_max_retries = min(max(effective_max_retries, 0), 2)

    db_path = Path(config.duckdb_path)
    if not db_path.exists():
        return {
            "success": False,
            "error": f"DuckDB file not found: {db_path}",
            "attempts_used": 0,
            "trace": [],
        }

    current_sql = sql
    trace: list[dict[str, Any]] = []
    last_diagnostics: dict[str, Any] | None = None
    last_error: str | None = None

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        for attempt in range(effective_max_retries + 1):
            guard = validate_and_rewrite_sql(current_sql, config)
            if not guard.allowed or not guard.rewritten_sql:
                last_error = guard.error or "Blocked by SQL guardrails."
                diag = diagnose_query_issue(
                    con,
                    current_sql,
                    error_message=f"{last_error} Hint: {guard.fix_hint or ''}".strip(),
                )
                last_diagnostics = diag
                trace.append(
                    {
                        "attempt": attempt,
                        "sql": current_sql,
                        "rewritten_sql": None,
                        "status": "guardrail_blocked",
                        "error": last_error,
                        "fix_hint": guard.fix_hint,
                        "row_count": None,
                        "diagnostics": diag,
                        "correction_prompt": diag["correction_prompt"],
                    }
                )
                if attempt < effective_max_retries and regenerate_fn is not None:
                    current_sql = regenerate_fn(diag["correction_prompt"], attempt + 1, diag)
                    continue
                break

            rewritten = guard.rewritten_sql
            try:
                cursor = con.execute(rewritten)
                col_names = [desc[0] for desc in (cursor.description or [])]
                raw_rows = cursor.fetchall()
                rows = [
                    {col: _serialize_value(val) for col, val in zip(col_names, row)}
                    for row in raw_rows
                ]
                row_count = len(rows)

                if row_count == 0 and treat_empty_as_anomaly:
                    last_error = "Query returned 0 rows (unexpected empty result set)."
                    diag = diagnose_query_issue(
                        con,
                        rewritten,
                        is_empty_result=True,
                    )
                    last_diagnostics = diag
                    trace.append(
                        {
                            "attempt": attempt,
                            "sql": current_sql,
                            "rewritten_sql": rewritten,
                            "status": "empty_result_anomaly",
                            "error": last_error,
                            "row_count": 0,
                            "diagnostics": diag,
                            "correction_prompt": diag["correction_prompt"],
                        }
                    )
                    if attempt < effective_max_retries and regenerate_fn is not None:
                        current_sql = regenerate_fn(diag["correction_prompt"], attempt + 1, diag)
                        continue
                    return {
                        "success": False,
                        "empty_anomaly": True,
                        "error": last_error,
                        "columns": col_names,
                        "rows": [],
                        "row_count": 0,
                        "rewritten_sql": rewritten,
                        "attempts_used": attempt + 1,
                        "diagnostics": last_diagnostics,
                        "correction_prompt": diag["correction_prompt"],
                        "trace": trace,
                        "warnings": guard.warnings,
                    }

                trace.append(
                    {
                        "attempt": attempt,
                        "sql": current_sql,
                        "rewritten_sql": rewritten,
                        "status": "success",
                        "error": None,
                        "row_count": row_count,
                    }
                )
                return {
                    "success": True,
                    "columns": col_names,
                    "rows": rows,
                    "row_count": row_count,
                    "rewritten_sql": rewritten,
                    "limit_applied": guard.limit_applied,
                    "was_clamped": guard.was_clamped,
                    "warnings": guard.warnings,
                    "attempts_used": attempt + 1,
                    "trace": trace,
                }

            except duckdb.Error as exc:
                tb = traceback.format_exc()
                last_error = str(exc)
                diag = diagnose_query_issue(
                    con,
                    rewritten,
                    error_message=last_error,
                    error_traceback=tb,
                )
                last_diagnostics = diag
                trace.append(
                    {
                        "attempt": attempt,
                        "sql": current_sql,
                        "rewritten_sql": rewritten,
                        "status": "execution_error",
                        "error": last_error,
                        "traceback": tb,
                        "row_count": None,
                        "diagnostics": diag,
                        "correction_prompt": diag["correction_prompt"],
                    }
                )
                if attempt < effective_max_retries and regenerate_fn is not None:
                    current_sql = regenerate_fn(diag["correction_prompt"], attempt + 1, diag)
                    continue
                break

        return {
            "success": False,
            "error": last_error or "Query failed.",
            "attempts_used": len(trace),
            "diagnostics": last_diagnostics,
            "correction_prompt": last_diagnostics["correction_prompt"] if last_diagnostics else None,
            "trace": trace,
        }
    finally:
        con.close()
