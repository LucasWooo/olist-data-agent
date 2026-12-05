"""0105: Parse dbt compiled SQL with sqlglot and generate lineage.json & quality_report.json."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DBT_TARGET = PROJECT_ROOT / "dbt_project" / "target"
COMPILED_MODELS_DIR = DBT_TARGET / "compiled" / "olist_dw" / "models"
MANIFEST_PATH = DBT_TARGET / "manifest.json"
RUN_RESULTS_PATH = DBT_TARGET / "run_results.json"
WAREHOUSE_PATH = PROJECT_ROOT / "data" / "warehouse" / "olist_dw.duckdb"
LINEAGE_OUT = PROJECT_ROOT / "data" / "warehouse" / "lineage.json"
QUALITY_OUT = PROJECT_ROOT / "data" / "warehouse" / "quality_report.json"


def _extract_table_refs(sql_text: str) -> list[str]:
    """Use sqlglot DuckDB AST to extract all upstream table references."""
    refs: set[str] = set()
    try:
        tree = sqlglot.parse_one(sql_text, read="duckdb")
    except Exception:
        return []
    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE) if cte.alias_or_name}
    for tbl in tree.find_all(exp.Table):
        name = tbl.name
        if not name:
            continue
        if not tbl.db and name.lower() in cte_names:
            continue
        parts = [p for p in (tbl.catalog, tbl.db, tbl.name) if p]
        # Drop default database name if present (e.g. olist_dw.staging.stg_orders -> staging.stg_orders)
        if len(parts) == 3:
            parts = parts[1:]
        refs.add(".".join(parts))
    return sorted(refs)


def build_lineage() -> dict[str, Any]:
    """Build model-level & SQL-parsed lineage graph from compiled dbt SQL and manifest."""
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8")) if MANIFEST_PATH.exists() else {}
    manifest_nodes = manifest.get("nodes", {})

    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, str]] = []
    downstream_map: dict[str, set[str]] = {}

    # Register sources from manifest
    for src_key, src_info in manifest.get("sources", {}).items():
        schema_name = src_info.get("schema", "raw")
        tbl_name = src_info.get("name", src_key.split(".")[-1])
        fq_name = f"{schema_name}.{tbl_name}"
        nodes[fq_name] = {
            "name": tbl_name,
            "schema": schema_name,
            "layer": "raw",
            "materialized": "table",
            "upstream": [],
            "downstream": [],
        }

    # Parse compiled SQL files with sqlglot
    sql_files = sorted(COMPILED_MODELS_DIR.rglob("*.sql")) if COMPILED_MODELS_DIR.exists() else []
    model_meta_by_name: dict[str, dict[str, Any]] = {}
    for node_info in manifest_nodes.values():
        if node_info.get("resource_type") == "model":
            model_meta_by_name[node_info["name"]] = node_info

    for sql_file in sql_files:
        model_name = sql_file.stem
        if model_name not in model_meta_by_name:
            continue
        layer = sql_file.relative_to(COMPILED_MODELS_DIR).parts[0]
        meta = model_meta_by_name[model_name]
        schema_name = meta.get("schema") or layer
        fq_name = f"{schema_name}.{model_name}"
        sql_text = sql_file.read_text(encoding="utf-8")
        upstream = _extract_table_refs(sql_text)

        nodes[fq_name] = {
            "name": model_name,
            "schema": schema_name,
            "layer": layer,
            "materialized": meta.get("config", {}).get("materialized", "view"),
            "description": meta.get("description", ""),
            "columns": list(meta.get("columns", {}).keys()),
            "upstream": upstream,
            "downstream": [],
            "compiled_path": str(sql_file.relative_to(PROJECT_ROOT).as_posix()),
        }
        for up in upstream:
            edges.append({"source": up, "target": fq_name})
            downstream_map.setdefault(up, set()).add(fq_name)

    for fq_name, ds in downstream_map.items():
        if fq_name in nodes:
            nodes[fq_name]["downstream"] = sorted(ds)

    lineage = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_nodes": len(nodes),
        "total_edges": len(edges),
        "nodes": nodes,
        "edges": sorted(edges, key=lambda e: (e["source"], e["target"])),
    }
    LINEAGE_OUT.parent.mkdir(parents=True, exist_ok=True)
    LINEAGE_OUT.write_text(json.dumps(lineage, indent=2, ensure_ascii=False), encoding="utf-8")
    return lineage


def build_quality_report() -> dict[str, Any]:
    """Generate quality_report.json from dbt run_results.json, manifest.json, and DuckDB stats."""
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8")) if MANIFEST_PATH.exists() else {}
    run_results = json.loads(RUN_RESULTS_PATH.read_text(encoding="utf-8")) if RUN_RESULTS_PATH.exists() else {}

    manifest_nodes = manifest.get("nodes", {})
    tests: list[dict[str, Any]] = []
    models: list[dict[str, Any]] = []

    for res in run_results.get("results", []):
        uid = res.get("unique_id", "")
        node = manifest_nodes.get(uid, {})
        rtype = node.get("resource_type")
        entry = {
            "unique_id": uid,
            "name": node.get("name", uid),
            "status": res.get("status"),
            "execution_time_s": round(float(res.get("execution_time", 0.0)), 4),
            "failures": res.get("failures"),
            "message": res.get("message"),
        }
        if rtype == "test":
            entry["test_metadata"] = node.get("test_metadata", {}).get("name")
            entry["column_name"] = node.get("column_name")
            tests.append(entry)
        elif rtype == "model":
            entry["schema"] = node.get("schema")
            models.append(entry)

    # Query DuckDB for row counts & key business integrity metrics
    con = duckdb.connect(str(WAREHOUSE_PATH), read_only=True)
    table_counts: dict[str, int] = {}
    for schema, tbl in con.execute(
        """
        SELECT table_schema, table_name
        FROM information_schema.tables
        WHERE table_schema IN ('raw', 'staging', 'intermediate', 'marts')
        ORDER BY table_schema, table_name
        """
    ).fetchall():
        cnt = con.execute(f'SELECT COUNT(*) FROM "{schema}"."{tbl}"').fetchone()[0]
        table_counts[f"{schema}.{tbl}"] = int(cnt)

    repeat_stats = con.execute(
        """
        SELECT
            COUNT(*) AS total_unique_customers,
            SUM(CASE WHEN is_repeat_customer THEN 1 ELSE 0 END) AS repeat_customers,
            SUM(CASE WHEN is_repeat_customer THEN 1.0 ELSE 0.0 END) / NULLIF(COUNT(*), 0) AS repeat_rate
        FROM marts.dim_customers
        """
    ).fetchone()

    pay_stats = con.execute(
        """
        SELECT
            (SELECT SUM(payment_value) FROM raw.raw_order_payments) AS raw_total,
            (SELECT SUM(total_payment_value) FROM marts.fct_orders) AS fct_total
        """
    ).fetchone()
    con.close()

    raw_pay = float(pay_stats[0] or 0.0)
    fct_pay = float(pay_stats[1] or 0.0)
    rel_diff = abs(fct_pay - raw_pay) / raw_pay if raw_pay else 0.0

    passed_tests = sum(1 for t in tests if t["status"] == "pass")
    failed_tests = sum(1 for t in tests if t["status"] not in ("pass", "warn"))
    passed_models = sum(1 for m in models if m["status"] == "success")

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dbt_summary": {
            "total_models": len(models),
            "passed_models": passed_models,
            "total_tests": len(tests),
            "passed_tests": passed_tests,
            "failed_tests": failed_tests,
            "all_passed": failed_tests == 0 and passed_models == len(models),
        },
        "integrity_checks": {
            "total_unique_customers": int(repeat_stats[0]),
            "repeat_customers": int(repeat_stats[1]),
            "repeat_purchase_rate": round(float(repeat_stats[2]), 6),
            "raw_payment_total": round(raw_pay, 2),
            "fct_payment_total": round(fct_pay, 2),
            "payment_relative_diff": rel_diff,
        },
        "table_row_counts": table_counts,
        "tests": tests,
    }
    QUALITY_OUT.parent.mkdir(parents=True, exist_ok=True)
    QUALITY_OUT.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report


def main() -> int:
    lineage = build_lineage()
    report = build_quality_report()
    print(f"Lineage generated: {lineage['total_nodes']} nodes, {lineage['total_edges']} edges -> {LINEAGE_OUT}")
    print(
        f"Quality report generated: {report['dbt_summary']['passed_tests']}/{report['dbt_summary']['total_tests']} tests passed "
        f"-> {QUALITY_OUT}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
