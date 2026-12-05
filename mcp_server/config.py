"""Configuration loader for the generic warehouse MCP server."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class GranularityRule(BaseModel):
    """Defines an incompatible direct join between two tables or grains."""

    left_table: str | None = None
    right_table: str | None = None
    left_grain: str | None = None
    right_grain: str | None = None
    reason: str = "Direct join between incompatible granularities may cause fan-out duplication."
    suggestion: str = (
        "Pre-aggregate at least one side in a CTE or subquery by the join key before joining."
    )


class WarehouseConfig(BaseModel):
    """Runtime configuration pointing to any DuckDB warehouse and metadata files."""

    duckdb_path: str = Field(default="data/warehouse/olist_dw.duckdb")
    semantic_dict_path: str = Field(default="data/warehouse/metrics.json")
    lineage_path: str = Field(default="data/warehouse/lineage.json")
    quality_report_path: str = Field(default="data/warehouse/quality_report.json")
    granularity_rules_path: str | None = Field(default=None)
    max_query_limit: int = Field(default=500, ge=1)
    max_retries: int = Field(default=2, ge=0, le=5)
    granularity_rules: list[GranularityRule] = Field(default_factory=list)
    table_grains: dict[str, str] = Field(default_factory=dict)

    def resolve_path(self, path_str: str | None) -> Path | None:
        if not path_str:
            return None
        p = Path(path_str)
        if p.is_absolute() or p.exists():
            return p
        return PROJECT_ROOT / p

    def load_granularity_config(self) -> tuple[list[GranularityRule], dict[str, str]]:
        """Load granularity rules & table_grains from inline config, granularity_rules_path, or semantic_dict."""
        rules: list[GranularityRule] = list(self.granularity_rules)
        grains: dict[str, str] = {k.lower(): v for k, v in self.table_grains.items()}

        def _ingest_dict(data: dict[str, Any]) -> None:
            for item in data.get("granularity_rules", []):
                if isinstance(item, dict):
                    rules.append(GranularityRule(**item))
            for tbl, grain in data.get("table_grains", {}).items():
                grains.setdefault(tbl.lower(), str(grain))
            # Also support tables.<name>.grain inside semantic_dict
            tables_meta = data.get("tables", {})
            if isinstance(tables_meta, dict):
                for tbl, meta in tables_meta.items():
                    if isinstance(meta, dict) and meta.get("grain"):
                        grains.setdefault(tbl.lower(), str(meta["grain"]))

        if self.granularity_rules_path:
            p = self.resolve_path(self.granularity_rules_path)
            if p and p.exists():
                _ingest_dict(_read_structured_file(p))

        sem_p = self.resolve_path(self.semantic_dict_path)
        if sem_p and sem_p.exists():
            _ingest_dict(_read_structured_file(sem_p))

        return rules, grains


def _read_structured_file(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    if path.suffix.lower() in {".yaml", ".yml"}:
        data = yaml.safe_load(text)
    else:
        data = json.loads(text)
    return data if isinstance(data, dict) else {}


def load_config(config_path: str | Path | None = None) -> WarehouseConfig:
    """Load WarehouseConfig from an optional file path + environment variable overrides."""
    file_path = config_path or os.environ.get("WAREHOUSE_CONFIG_PATH")
    data: dict[str, Any] = {}
    if file_path:
        p = Path(file_path)
        if p.exists():
            data = _read_structured_file(p)

    env_overrides: dict[str, Any] = {
        "duckdb_path": os.environ.get("WAREHOUSE_DUCKDB_PATH") or os.environ.get("DUCKDB_PATH"),
        "semantic_dict_path": os.environ.get("WAREHOUSE_SEMANTIC_DICT_PATH")
        or os.environ.get("SEMANTIC_DICT_PATH"),
        "lineage_path": os.environ.get("WAREHOUSE_LINEAGE_PATH") or os.environ.get("LINEAGE_PATH"),
        "quality_report_path": os.environ.get("WAREHOUSE_QUALITY_REPORT_PATH")
        or os.environ.get("QUALITY_REPORT_PATH"),
        "granularity_rules_path": os.environ.get("WAREHOUSE_GRANULARITY_RULES_PATH")
        or os.environ.get("GRANULARITY_RULES_PATH"),
    }
    for k, v in env_overrides.items():
        if v:
            data[k] = v

    if os.environ.get("WAREHOUSE_MAX_QUERY_LIMIT"):
        data["max_query_limit"] = int(os.environ["WAREHOUSE_MAX_QUERY_LIMIT"])
    if os.environ.get("WAREHOUSE_MAX_RETRIES"):
        data["max_retries"] = int(os.environ["WAREHOUSE_MAX_RETRIES"])

    return WarehouseConfig(**data)
