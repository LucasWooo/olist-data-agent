"""Custom business metrics store with sqlglot + DuckDB EXPLAIN validation and live lineage registration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import duckdb
import sqlglot
from pydantic import BaseModel, Field, field_validator
from sqlglot import exp

from mcp_server.config import WarehouseConfig
from mcp_server.guardrails import FORBIDDEN_NODE_TYPES


class MetricValidationError(ValueError):
    """Raised when a metric definition fails AST or DuckDB EXPLAIN validation."""


def _normalize_metric_type(val: str) -> Literal["additive", "ratio"]:
    mapping = {
        "additive": "additive",
        "ratio": "ratio",
        "累加型": "additive",
        "比率型": "ratio",
    }
    key = val.strip().lower() if val.isascii() else val.strip()
    if key not in mapping:
        raise ValueError(f"Unsupported metric_type '{val}'. Must be 'additive'/'累加型' or 'ratio'/'比率型'.")
    return mapping[key]  # type: ignore[return-value]


class MetricDefinition(BaseModel):
    """Schema for a standard or custom business metric."""

    name: str = Field(..., min_length=1)
    display_name: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    description: str | None = None
    sql_expression: str = Field(..., min_length=1)
    base_table: str = Field(..., min_length=1)
    granularity: str = Field(default="row", min_length=1)
    filter_condition: str | None = None
    metric_type: Literal["additive", "ratio"] = "additive"
    drill_down_dimensions: list[str] = Field(default_factory=list)
    is_custom: bool = True
    upstream_dependencies: list[dict[str, str]] = Field(default_factory=list)
    tier: Literal["certified", "draft", "deprecated"] = "certified"
    domain: str = "通用"
    level: int = Field(default=1, ge=0, le=5)
    parent_metric: str | None = None
    edge_type: Literal["identity", "driver"] = "identity"
    direction: Literal["higher_is_better", "lower_is_better"] = "higher_is_better"
    alert_threshold_pct: float = Field(default=0.05, ge=0.0)
    format: str = "number"
    default_time_col: str | None = None
    ai_hint: str | None = None
    starter_questions: list[str] = Field(default_factory=list)

    @field_validator("metric_type", mode="before")
    @classmethod
    def validate_metric_type(cls, v: Any) -> str:
        return _normalize_metric_type(str(v))

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Metric name cannot be empty.")
        return cleaned


def _parse_and_check_expr(expr_sql: str, label: str) -> exp.Expression:
    try:
        parsed = sqlglot.parse_one(expr_sql, read="duckdb")
    except sqlglot.errors.ParseError as exc:
        raise MetricValidationError(f"Invalid SQL syntax in {label}: {exc}") from exc

    for node in parsed.walk():
        if isinstance(node, FORBIDDEN_NODE_TYPES):
            raise MetricValidationError(
                f"Forbidden SQL operation {type(node).__name__.upper()} in {label}."
            )
    return parsed


def _extract_column_dependencies(
    expr: exp.Expression,
    default_table: str,
) -> list[dict[str, str]]:
    deps: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for col in expr.find_all(exp.Column):
        col_name = col.name
        if not col_name or col_name == "*":
            continue
        tbl_name = col.table if col.table else default_table
        key = (tbl_name, col_name)
        if key not in seen:
            seen.add(key)
            deps.append({"table": tbl_name, "column": col_name})
    return deps


def _quote_table_ref(table_ref: str) -> str:
    parts = [p.strip() for p in table_ref.split(".") if p.strip()]
    return ".".join('"' + p.replace('"', '""') + '"' for p in parts)


class MetricsStore:
    """Manages semantic dictionary metrics and real-time lineage registration."""

    def __init__(self, config: WarehouseConfig) -> None:
        self.config = config

    def _load_semantic_dict(self) -> dict[str, Any]:
        path = self.config.resolve_path(self.config.semantic_dict_path) or Path(self.config.semantic_dict_path)
        if not path.exists():
            return {"version": "1.0", "tables": {}, "metrics": [], "granularity_rules": []}
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            return {"version": "1.0", "tables": {}, "metrics": [], "granularity_rules": []}
        data = json.loads(text)
        data.setdefault("metrics", [])
        data.setdefault("tables", {})
        data.setdefault("granularity_rules", [])
        return data

    def _save_semantic_dict(self, data: dict[str, Any]) -> None:
        path = self.config.resolve_path(self.config.semantic_dict_path) or Path(self.config.semantic_dict_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def list_metrics(
        self,
        *,
        tier: str | None = None,
        domain: str | None = None,
    ) -> list[dict[str, Any]]:
        data = self._load_semantic_dict()
        metrics = list(data.get("metrics", []))
        if tier is not None:
            metrics = [m for m in metrics if m.get("tier", "certified") == tier]
        if domain is not None:
            metrics = [m for m in metrics if m.get("domain") == domain]
        return metrics

    def search_metrics(self, query: str = "", limit: int = 10) -> list[dict[str, Any]]:
        metrics = self.list_metrics()
        q = query.strip().lower()
        if not q:
            return metrics[:limit]

        scored: list[tuple[int, dict[str, Any]]] = []
        for m in metrics:
            score = 0
            name = str(m.get("name", "")).lower()
            display = str(m.get("display_name", "")).lower()
            desc = str(m.get("description", "")).lower()
            synonyms = [str(s).lower() for s in m.get("synonyms", [])]
            if q == name or q in synonyms:
                score += 100
            elif q in name:
                score += 50
            if q in display:
                score += 30
            if any(q in s for s in synonyms):
                score += 40
            if q in desc:
                score += 15
            if score > 0:
                scored.append((score, m))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored[:limit]]

    def validate_metric(self, metric: MetricDefinition) -> list[dict[str, str]]:
        """Validate metric expression, filter, and drill-down dimensions via sqlglot + DuckDB EXPLAIN."""
        expr_ast = _parse_and_check_expr(metric.sql_expression, "sql_expression")
        deps = _extract_column_dependencies(expr_ast, metric.base_table)

        filter_sql = ""
        if metric.filter_condition and metric.filter_condition.strip():
            filter_ast = _parse_and_check_expr(metric.filter_condition, "filter_condition")
            for dep in _extract_column_dependencies(filter_ast, metric.base_table):
                if dep not in deps:
                    deps.append(dep)
            filter_sql = f" WHERE {metric.filter_condition}"

        quoted_table = _quote_table_ref(metric.base_table)
        explain_metric_sql = (
            f"EXPLAIN SELECT ({metric.sql_expression}) AS _metric_val "
            f"FROM {quoted_table}{filter_sql}"
        )

        db_path = Path(self.config.duckdb_path)
        if not db_path.exists():
            raise MetricValidationError(f"DuckDB file not found: {db_path}")

        con = duckdb.connect(str(db_path), read_only=True)
        try:
            try:
                con.execute(explain_metric_sql)
            except duckdb.Error as exc:
                raise MetricValidationError(
                    f"DuckDB validation failed for metric '{metric.name}': {exc}"
                ) from exc

            if metric.drill_down_dimensions:
                dim_selects = []
                for dim in metric.drill_down_dimensions:
                    dim_ast = _parse_and_check_expr(dim, f"drill_down_dimension '{dim}'")
                    for dep in _extract_column_dependencies(dim_ast, metric.base_table):
                        if dep not in deps:
                            deps.append(dep)
                    dim_selects.append(dim)

                explain_dims_sql = (
                    f"EXPLAIN SELECT {', '.join(dim_selects)} FROM {quoted_table} LIMIT 0"
                )
                try:
                    con.execute(explain_dims_sql)
                except duckdb.Error as exc:
                    raise MetricValidationError(
                        f"DuckDB validation failed for drill_down_dimensions of '{metric.name}': {exc}"
                    ) from exc
        finally:
            con.close()

        return deps

    def _register_metric_lineage(self, metric: MetricDefinition) -> dict[str, Any]:
        lineage_path = Path(self.config.lineage_path)
        if lineage_path.exists() and lineage_path.read_text(encoding="utf-8").strip():
            lineage = json.loads(lineage_path.read_text(encoding="utf-8"))
        else:
            lineage = {"nodes": [], "edges": []}

        lineage.setdefault("nodes", [])
        lineage.setdefault("edges", [])

        metric_node_id = f"metric.{metric.name}"
        metric_node = {
            "id": metric_node_id,
            "type": "metric",
            "name": metric.name,
            "display_name": metric.display_name or metric.name,
            "base_table": metric.base_table,
            "metric_type": metric.metric_type,
            "granularity": metric.granularity,
            "is_custom": metric.is_custom,
        }

        # Upsert metric node (support both dict-keyed and list-based nodes)
        nodes = lineage["nodes"]
        if isinstance(nodes, dict):
            nodes[metric_node_id] = metric_node
            lineage["total_nodes"] = len(nodes)
        else:
            existing_idx = next(
                (i for i, n in enumerate(nodes) if n.get("id") == metric_node_id),
                None,
            )
            if existing_idx is not None:
                nodes[existing_idx] = metric_node
            else:
                nodes.append(metric_node)

        # Remove previous edges targeting this metric node
        lineage["edges"] = [
            e for e in lineage["edges"] if e.get("target") != metric_node_id
        ]

        # Add upstream column/table edges
        if metric.upstream_dependencies:
            for dep in metric.upstream_dependencies:
                src_id = f"{dep['table']}.{dep['column']}"
                lineage["edges"].append(
                    {
                        "source": src_id,
                        "source_table": dep["table"],
                        "source_column": dep["column"],
                        "target": metric_node_id,
                        "relationship": "metric_dependency",
                    }
                )
        else:
            # E.g. COUNT(*) depends on the base_table itself
            lineage["edges"].append(
                {
                    "source": metric.base_table,
                    "source_table": metric.base_table,
                    "source_column": "*",
                    "target": metric_node_id,
                    "relationship": "metric_dependency",
                }
            )

        if "total_edges" in lineage:
            lineage["total_edges"] = len(lineage["edges"])

        lineage_path.parent.mkdir(parents=True, exist_ok=True)
        lineage_path.write_text(json.dumps(lineage, indent=2, ensure_ascii=False), encoding="utf-8")
        return lineage

    def upsert_metric(self, metric_input: MetricDefinition | dict[str, Any]) -> dict[str, Any]:
        """Validate and save/update a metric, then register its upstream lineage."""
        metric = (
            metric_input
            if isinstance(metric_input, MetricDefinition)
            else MetricDefinition(**metric_input)
        )
        deps = self.validate_metric(metric)
        metric.upstream_dependencies = deps

        sem_dict = self._load_semantic_dict()
        metrics_list: list[dict[str, Any]] = sem_dict.get("metrics", [])
        payload = metric.model_dump()

        existing_idx = next(
            (i for i, m in enumerate(metrics_list) if m.get("name") == metric.name),
            None,
        )
        action = "updated" if existing_idx is not None else "created"
        if existing_idx is not None:
            metrics_list[existing_idx] = payload
        else:
            metrics_list.append(payload)

        sem_dict["metrics"] = metrics_list
        self._save_semantic_dict(sem_dict)
        self._register_metric_lineage(metric)

        return {
            "status": action,
            "metric": payload,
            "upstream_dependencies": deps,
        }
