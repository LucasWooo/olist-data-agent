"""FastMCP server exposing generic DuckDB warehouse tools."""

from __future__ import annotations

import json
from collections import deque
from pathlib import Path
from typing import Any

import duckdb
from fastmcp import FastMCP

from mcp_server.attribution import run_metric_attribution
from mcp_server.config import WarehouseConfig, load_config
from mcp_server.metrics_store import MetricsStore
from mcp_server.retry_engine import execute_with_retry


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _load_json_safe(path_str: str) -> dict[str, Any]:
    path = Path(path_str)
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    data = json.loads(text)
    return data if isinstance(data, dict) else {"items": data}


def _extract_lineage_graph(lineage: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Normalize lineage.json into node map and directed edge list."""
    nodes_by_id: dict[str, dict[str, Any]] = {}
    raw_nodes = lineage.get("nodes", [])
    if isinstance(raw_nodes, dict):
        for nid, node in raw_nodes.items():
            if isinstance(node, dict):
                nodes_by_id[str(nid)] = {"id": str(nid), **node}
    elif isinstance(raw_nodes, list):
        for node in raw_nodes:
            if isinstance(node, dict) and node.get("id"):
                nodes_by_id[str(node["id"])] = node

    edges: list[dict[str, Any]] = []
    for edge in lineage.get("edges", []):
        if isinstance(edge, dict) and edge.get("source") and edge.get("target"):
            edges.append(edge)

    # Support optional dbt-style parent_map / child_map if present
    for child, parents in lineage.get("parent_map", {}).items():
        if isinstance(parents, list):
            for parent in parents:
                edges.append({"source": parent, "target": child, "relationship": "depends_on"})

    return nodes_by_id, edges


def create_server(config: WarehouseConfig | None = None) -> FastMCP:
    """Create a FastMCP server bound to the given WarehouseConfig (or env/file config)."""
    cfg = config or load_config()
    mcp = FastMCP("generic-warehouse-mcp")

    @mcp.tool()
    def search_metrics(query: str = "", limit: int = 10) -> dict[str, Any]:
        """Search defined business metrics by name, synonym, or description."""
        store = MetricsStore(cfg)
        matches = store.search_metrics(query=query, limit=limit)
        return {
            "query": query,
            "count": len(matches),
            "metrics": matches,
        }

    @mcp.tool()
    def get_schema_and_joins(table_names: list[str] | None = None) -> dict[str, Any]:
        """Dynamically inspect DuckDB tables, columns, row counts, joins, and granularity rules."""
        db_path = Path(cfg.duckdb_path)
        if not db_path.exists():
            return {"error": f"DuckDB file not found: {db_path}", "tables": {}}

        sem_dict = _load_json_safe(cfg.semantic_dict_path)
        sem_tables = sem_dict.get("tables", {}) if isinstance(sem_dict.get("tables"), dict) else {}
        rules, table_grains = cfg.load_granularity_config()

        filter_set = {t.lower() for t in table_names} if table_names else None

        con = duckdb.connect(str(db_path), read_only=True)
        try:
            raw_tables = con.execute(
                """
                SELECT table_schema, table_name, table_type
                FROM information_schema.tables
                WHERE table_schema NOT IN ('information_schema', 'pg_catalog')
                ORDER BY table_schema, table_name
                """
            ).fetchall()

            tables_out: dict[str, Any] = {}
            for schema_name, table_name, table_type in raw_tables:
                full_name = f"{schema_name}.{table_name}" if schema_name != "main" else table_name
                if filter_set is not None and not (
                    full_name.lower() in filter_set or table_name.lower() in filter_set
                ):
                    continue

                qtable = f"{_quote_ident(schema_name)}.{_quote_ident(table_name)}"
                row_count = int(con.execute(f"SELECT COUNT(*) FROM {qtable}").fetchone()[0])

                cols = con.execute(
                    """
                    SELECT column_name, data_type, is_nullable
                    FROM information_schema.columns
                    WHERE table_schema = ? AND table_name = ?
                    ORDER BY ordinal_position
                    """,
                    [schema_name, table_name],
                ).fetchall()

                meta = sem_tables.get(full_name) or sem_tables.get(table_name) or {}
                grain = table_grains.get(full_name.lower()) or table_grains.get(table_name.lower())

                tables_out[full_name] = {
                    "schema": schema_name,
                    "table_name": table_name,
                    "table_type": table_type,
                    "row_count": row_count,
                    "role": meta.get("role"),
                    "grain": grain or meta.get("grain"),
                    "primary_key": meta.get("primary_key"),
                    "foreign_keys": meta.get("foreign_keys", []),
                    "columns": [
                        {"name": c[0], "data_type": c[1], "nullable": c[2] == "YES"}
                        for c in cols
                    ],
                }

            return {
                "duckdb_path": str(db_path),
                "table_count": len(tables_out),
                "tables": tables_out,
                "joins": sem_dict.get("joins", []),
                "granularity_rules": [r.model_dump() for r in rules],
            }
        finally:
            con.close()

    @mcp.tool()
    def execute_safe_query(sql: str, allow_empty: bool = True) -> dict[str, Any]:
        """Validate SQL via AST guardrails, enforce LIMIT, and execute read-only on DuckDB."""
        return execute_with_retry(
            sql=sql,
            config=cfg,
            regenerate_fn=None,
            treat_empty_as_anomaly=not allow_empty,
            max_retries=0,
        )

    @mcp.tool()
    def analyze_lineage_impact(
        target: str,
        direction: str = "both",
        max_depth: int = 5,
    ) -> dict[str, Any]:
        """Trace upstream and/or downstream lineage impact for a table, column, or metric."""
        lineage = _load_json_safe(cfg.lineage_path)
        if not lineage:
            return {
                "target": target,
                "error": f"Lineage file not found or empty: {cfg.lineage_path}",
                "upstream": [],
                "downstream": [],
            }

        nodes_by_id, edges = _extract_lineage_graph(lineage)
        all_node_ids = set(nodes_by_id.keys())
        for e in edges:
            all_node_ids.add(str(e["source"]))
            all_node_ids.add(str(e["target"]))

        target_lower = target.lower()
        seeds = [
            nid
            for nid in sorted(all_node_ids)
            if nid.lower() == target_lower
            or nid.lower().endswith(f".{target_lower}")
            or nid.lower().startswith(f"{target_lower}.")
        ]
        if not seeds:
            seeds = [target]

        adj_down: dict[str, list[dict[str, Any]]] = {}
        adj_up: dict[str, list[dict[str, Any]]] = {}
        for e in edges:
            src = str(e["source"])
            tgt = str(e["target"])
            adj_down.setdefault(src, []).append(e)
            adj_up.setdefault(tgt, []).append(e)

        def _bfs(start_nodes: list[str], adj: dict[str, list[dict[str, Any]]], forward: bool) -> tuple[list[str], list[dict[str, Any]]]:
            visited: set[str] = set(start_nodes)
            result_nodes: list[str] = []
            result_edges: list[dict[str, Any]] = []
            queue: deque[tuple[str, int]] = deque((s, 0) for s in start_nodes)
            while queue:
                curr, depth = queue.popleft()
                if depth >= max_depth:
                    continue
                for edge in adj.get(curr, []):
                    result_edges.append(edge)
                    nxt = str(edge["target"] if forward else edge["source"])
                    if nxt not in visited:
                        visited.add(nxt)
                        result_nodes.append(nxt)
                        queue.append((nxt, depth + 1))
            return result_nodes, result_edges

        dir_norm = direction.lower()
        upstream_nodes: list[str] = []
        upstream_edges: list[dict[str, Any]] = []
        downstream_nodes: list[str] = []
        downstream_edges: list[dict[str, Any]] = []

        if dir_norm in ("upstream", "both"):
            upstream_nodes, upstream_edges = _bfs(seeds, adj_up, forward=False)
        if dir_norm in ("downstream", "both"):
            downstream_nodes, downstream_edges = _bfs(seeds, adj_down, forward=True)

        return {
            "target": target,
            "matched_seeds": seeds,
            "direction": dir_norm,
            "upstream_nodes": upstream_nodes,
            "downstream_nodes": downstream_nodes,
            "upstream_edges": upstream_edges,
            "downstream_edges": downstream_edges,
            "node_details": {
                nid: nodes_by_id[nid]
                for nid in set(seeds + upstream_nodes + downstream_nodes)
                if nid in nodes_by_id
            },
        }

    @mcp.tool()
    def get_quality_report(
        table_name: str | None = None,
        status_filter: str | None = None,
    ) -> dict[str, Any]:
        """Return warehouse data quality assertion results from quality_report.json."""
        report = _load_json_safe(cfg.quality_report_path)
        if not report:
            return {
                "error": f"Quality report not found or empty: {cfg.quality_report_path}",
                "checks": [],
            }

        raw_checks = (
            report.get("checks")
            or report.get("results")
            or report.get("tests")
            or report.get("items")
            or []
        )
        filtered: list[dict[str, Any]] = []
        for item in raw_checks:
            if not isinstance(item, dict):
                continue
            if table_name:
                tbl = str(
                    item.get("table")
                    or item.get("model")
                    or item.get("table_name")
                    or item.get("name")
                    or item.get("unique_id")
                    or ""
                )
                if table_name.lower() not in tbl.lower():
                    continue
            if status_filter:
                st = str(item.get("status") or "")
                if st.lower() != status_filter.lower():
                    continue
            filtered.append(item)

        return {
            "quality_report_path": cfg.quality_report_path,
            "summary": report.get("summary") or report.get("dbt_summary") or {},
            "integrity_checks": report.get("integrity_checks", {}),
            "total_matched": len(filtered),
            "checks": filtered,
        }

    @mcp.tool()
    def run_attribution(
        metric_name: str,
        baseline_period: str,
        target_period: str,
        dimensions: list[str] | None = None,
        date_column: str | None = None,
        top_k: int = 5,
    ) -> dict[str, Any]:
        """Run dimensional variance attribution for a metric between baseline and target periods."""
        return run_metric_attribution(
            config=cfg,
            metric_name=metric_name,
            baseline_period=baseline_period,
            target_period=target_period,
            dimensions=dimensions,
            date_column=date_column,
            top_k=top_k,
        )

    return mcp


mcp = create_server()

if __name__ == "__main__":
    mcp.run()
