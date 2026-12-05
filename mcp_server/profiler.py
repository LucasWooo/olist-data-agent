"""Cold-start semantic & schema profiler for any DuckDB warehouse."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import duckdb

TEMPORAL_TYPES = {"DATE", "TIMESTAMP", "TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE", "DATETIME"}
NUMERIC_TYPES = {
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "INT",
    "INT4",
    "BIGINT",
    "INT8",
    "HUGEINT",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UBIGINT",
    "FLOAT",
    "FLOAT4",
    "DOUBLE",
    "FLOAT8",
    "DECIMAL",
    "NUMERIC",
    "REAL",
}
STRING_TYPES = {"VARCHAR", "TEXT", "STRING", "CHAR", "BPCHAR"}
SYSTEM_SCHEMAS = {"information_schema", "pg_catalog", "temp"}


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _normalize_base_type(data_type: str) -> str:
    upper = data_type.upper().strip()
    return upper.split("(")[0].strip()


def _is_id_like(col_name: str) -> bool:
    lower = col_name.lower()
    return (
        lower == "id"
        or lower.endswith("_id")
        or lower.endswith("_key")
        or lower.endswith("_uuid")
        or lower.endswith("_sk")
    )


def _table_stem(table_name: str) -> str:
    lower = table_name.lower()
    for prefix in ("fct_", "fact_", "dim_", "mart_", "stg_", "int_"):
        if lower.startswith(prefix):
            return lower[len(prefix) :]
    return lower


def _singularize(word: str) -> str:
    if word.endswith("ies") and len(word) > 3:
        return word[:-3] + "y"
    if word.endswith("ses") and len(word) > 3:
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss") and len(word) > 1:
        return word[:-1]
    return word


def profile_duckdb(
    duckdb_path: str | Path,
    *,
    schemas: list[str] | None = None,
    max_enum_cardinality: int = 20,
    pk_uniqueness_threshold: float = 0.99,
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    """Connect to any DuckDB database and profile tables, keys, enums, roles, and draft metrics."""
    db_path = Path(duckdb_path)
    if not db_path.exists():
        raise FileNotFoundError(f"DuckDB file not found: {db_path}")

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        tables_query = """
            SELECT table_schema, table_name, table_type
            FROM information_schema.tables
            WHERE table_schema NOT IN ('information_schema', 'pg_catalog')
            ORDER BY table_schema, table_name
        """
        raw_tables = con.execute(tables_query).fetchall()
        if schemas:
            allowed = {s.lower() for s in schemas}
            raw_tables = [t for t in raw_tables if t[0].lower() in allowed]

        table_profiles: dict[str, dict[str, Any]] = {}
        pk_registry: dict[str, list[tuple[str, str]]] = {}  # col_lower -> [(full_table, col_name)]

        for schema_name, table_name, table_type in raw_tables:
            if schema_name.lower() in SYSTEM_SCHEMAS:
                continue
            full_name = f"{schema_name}.{table_name}" if schema_name != "main" else table_name
            qualified_sql = f"{_quote_ident(schema_name)}.{_quote_ident(table_name)}"

            row_count = int(con.execute(f"SELECT COUNT(*) FROM {qualified_sql}").fetchone()[0])

            cols_meta = con.execute(
                """
                SELECT column_name, data_type
                FROM information_schema.columns
                WHERE table_schema = ? AND table_name = ?
                ORDER BY ordinal_position
                """,
                [schema_name, table_name],
            ).fetchall()

            columns_info: list[dict[str, Any]] = []
            pk_candidates: list[str] = []
            time_ranges: dict[str, dict[str, Any]] = {}
            enum_values: dict[str, list[Any]] = {}

            if cols_meta:
                # Batch non-null & distinct counts in one scan
                agg_parts = []
                for idx, (col_name, _) in enumerate(cols_meta):
                    qcol = _quote_ident(col_name)
                    agg_parts.append(f"COUNT({qcol}) AS nn_{idx}")
                    agg_parts.append(f"COUNT(DISTINCT {qcol}) AS dc_{idx}")
                stats_row = con.execute(
                    f"SELECT {', '.join(agg_parts)} FROM {qualified_sql}"
                ).fetchone()
            else:
                stats_row = ()

            for idx, (col_name, data_type) in enumerate(cols_meta):
                non_null_count = int(stats_row[idx * 2]) if row_count > 0 else 0
                distinct_count = int(stats_row[idx * 2 + 1]) if row_count > 0 else 0
                null_rate = (row_count - non_null_count) / row_count if row_count > 0 else 0.0
                uniqueness_ratio = distinct_count / row_count if row_count > 0 else 0.0

                is_pk = (
                    row_count > 0
                    and null_rate <= (1.0 - pk_uniqueness_threshold)
                    and uniqueness_ratio > pk_uniqueness_threshold
                )
                if is_pk:
                    pk_candidates.append(col_name)
                    pk_registry.setdefault(col_name.lower(), []).append((full_name, col_name))

                base_type = _normalize_base_type(data_type)
                col_entry: dict[str, Any] = {
                    "name": col_name,
                    "data_type": data_type,
                    "non_null_count": non_null_count,
                    "distinct_count": distinct_count,
                    "null_rate": round(null_rate, 6),
                    "uniqueness_ratio": round(uniqueness_ratio, 6),
                    "is_pk_candidate": is_pk,
                }

                qcol = _quote_ident(col_name)
                if base_type in TEMPORAL_TYPES and non_null_count > 0:
                    min_val, max_val = con.execute(
                        f"SELECT MIN({qcol})::VARCHAR, MAX({qcol})::VARCHAR FROM {qualified_sql}"
                    ).fetchone()
                    time_range = {"min": min_val, "max": max_val, "non_null_count": non_null_count}
                    time_ranges[col_name] = time_range
                    col_entry["time_range"] = time_range

                if (
                    row_count > 0
                    and 1 <= distinct_count <= max_enum_cardinality
                    and (base_type in STRING_TYPES or base_type == "BOOLEAN" or not is_pk)
                    and not _is_id_like(col_name)
                ):
                    vals = [
                        r[0]
                        for r in con.execute(
                            f"SELECT DISTINCT {qcol} FROM {qualified_sql} "
                            f"WHERE {qcol} IS NOT NULL ORDER BY 1 LIMIT ?",
                            [max_enum_cardinality],
                        ).fetchall()
                    ]
                    enum_values[col_name] = vals
                    col_entry["enum_values"] = vals

                columns_info.append(col_entry)

            table_profiles[full_name] = {
                "schema": schema_name,
                "table_name": table_name,
                "full_name": full_name,
                "table_type": table_type,
                "row_count": row_count,
                "columns": columns_info,
                "pk_candidates": pk_candidates,
                "fk_candidates": [],
                "time_ranges": time_ranges,
                "enum_values": enum_values,
                "role": "unknown",
            }

        # Infer foreign key naming associations
        for full_name, prof in table_profiles.items():
            own_pks = set(prof["pk_candidates"])
            table_fks: list[dict[str, Any]] = []
            for col in prof["columns"]:
                cname = col["name"]
                clower = cname.lower()
                if not _is_id_like(cname):
                    continue
                # Match against other tables' PK candidates
                matched_targets = [
                    (tgt_tbl, tgt_col)
                    for tgt_tbl, tgt_col in pk_registry.get(clower, [])
                    if tgt_tbl != full_name
                ]
                # Also match <stem>_id -> <stem>.id
                if not matched_targets and clower.endswith("_id"):
                    stem = clower[:-3]
                    for other_tbl, other_prof in table_profiles.items():
                        if other_tbl == full_name:
                            continue
                        other_stem = _singularize(_table_stem(other_prof["table_name"]))
                        if other_stem == _singularize(stem) and "id" in [
                            p.lower() for p in other_prof["pk_candidates"]
                        ]:
                            matched_targets.append((other_tbl, "id"))

                for tgt_tbl, tgt_col in matched_targets:
                    if cname not in own_pks or tgt_tbl != full_name:
                        table_fks.append(
                            {
                                "column": cname,
                                "references_table": tgt_tbl,
                                "references_column": tgt_col,
                                "confidence": "high" if clower in pk_registry else "medium",
                            }
                        )
            prof["fk_candidates"] = table_fks

        # Role classification (fact vs dimension) & draft metrics generation
        draft_metrics: list[dict[str, Any]] = []
        semantic_tables: dict[str, Any] = {}

        for full_name, prof in table_profiles.items():
            tname_lower = prof["table_name"].lower()
            has_time = len(prof["time_ranges"]) > 0
            fk_count = len(prof["fk_candidates"])
            numeric_measures = [
                c["name"]
                for c in prof["columns"]
                if _normalize_base_type(c["data_type"]) in NUMERIC_TYPES
                and not _is_id_like(c["name"])
                and not re.search(r"(zip|code|lat|lng|latitude|longitude|year|month|day)$", c["name"].lower())
            ]

            if tname_lower.startswith(("fct_", "fact_", "mart_")):
                role = "fact"
            elif tname_lower.startswith(("dim_",)):
                role = "dimension"
            else:
                fact_score = (2 if has_time else 0) + (2 if fk_count >= 2 else 0) + (
                    1 if len(numeric_measures) >= 1 else 0
                )
                dim_score = (2 if prof["pk_candidates"] and fk_count == 0 else 0) + (
                    1 if not has_time else 0
                )
                role = "fact" if fact_score > dim_score else "dimension"

            prof["role"] = role
            drill_dims = list(prof["enum_values"].keys()) + list(prof["time_ranges"].keys())

            semantic_tables[full_name] = {
                "role": role,
                "row_count": prof["row_count"],
                "primary_key": prof["pk_candidates"][0] if prof["pk_candidates"] else None,
                "foreign_keys": prof["fk_candidates"],
                "time_columns": list(prof["time_ranges"].keys()),
                "enum_columns": list(prof["enum_values"].keys()),
            }

            if role == "fact":
                stem = _table_stem(prof["table_name"])
                draft_metrics.append(
                    {
                        "name": f"{stem}_count",
                        "display_name": f"{stem.replace('_', ' ').title()} Count",
                        "synonyms": [f"{stem} count", f"number of {stem}"],
                        "sql_expression": "COUNT(*)",
                        "base_table": full_name,
                        "granularity": prof["pk_candidates"][0] if prof["pk_candidates"] else "row",
                        "filter_condition": None,
                        "metric_type": "additive",
                        "drill_down_dimensions": drill_dims,
                        "tier": "draft",
                    }
                )
                for mcol in numeric_measures[:5]:
                    m_name = mcol if mcol.lower().startswith("total_") else f"total_{mcol}"
                    m_disp = (
                        mcol.replace("_", " ").title()
                        if mcol.lower().startswith("total_")
                        else f"Total {mcol.replace('_', ' ').title()}"
                    )
                    draft_metrics.append(
                        {
                            "name": m_name,
                            "display_name": m_disp,
                            "synonyms": [f"sum of {mcol}", f"total {mcol}"],
                            "sql_expression": f"SUM({mcol})",
                            "base_table": full_name,
                            "granularity": prof["pk_candidates"][0] if prof["pk_candidates"] else "row",
                            "filter_condition": None,
                            "metric_type": "additive",
                            "drill_down_dimensions": drill_dims,
                            "tier": "draft",
                        }
                    )

        draft_semantic_dict = {
            "version": "1.0",
            "tables": semantic_tables,
            "metrics": draft_metrics,
            "granularity_rules": [],
        }

        result = {
            "duckdb_path": str(db_path),
            "table_count": len(table_profiles),
            "tables": table_profiles,
            "draft_semantic_dict": draft_semantic_dict,
        }

        if output_path:
            out_p = Path(output_path)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(draft_semantic_dict, indent=2, ensure_ascii=False), encoding="utf-8")

        return result
    finally:
        con.close()
