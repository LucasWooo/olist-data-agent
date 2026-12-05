"""Tests for agent orchestration, disambiguation, generic attribution, and evolution memory."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

import agent.attribution  # noqa: F401 - ensures delegation registration
from agent.attribution import run_attribution
from agent.client import DataAgentClient, LLMConfig, MCPWarehouseAdapter
from agent.disambiguator import MetricDisambiguator
from mcp_server.attribution import run_metric_attribution
from mcp_server.config import WarehouseConfig


class InMemoryEvolutionStore:
    """Lightweight evolution_store test double implementing term/pitfall/example hooks."""

    def __init__(self) -> None:
        self.terms: list[dict[str, Any]] = []
        self.pitfalls: list[dict[str, Any]] = [
            {"table": "fct_orders", "note": "Use paid_amount for paid GMV."}
        ]
        self.examples: list[dict[str, Any]] = [
            {"question": "各区域销售额", "sql": "SELECT region, SUM(revenue) FROM sales_events GROUP BY 1"}
        ]

    def add_term_memory(
        self,
        *,
        term: str,
        definition: str,
        metric_name: str | None = None,
        caliber: str | None = None,
    ) -> None:
        self.terms.append(
            {
                "term": term,
                "definition": definition,
                "metric_name": metric_name,
                "caliber": caliber,
            }
        )

    def search_terms(self, query: str) -> list[dict[str, Any]]:
        q = query.lower()
        return [
            t
            for t in self.terms
            if t["term"].lower() in q
            or any(tok in q for tok in ("gmv", "成交额", "延误率") if tok in t["term"].lower())
        ]

    def search_pitfalls(self, query: str) -> list[dict[str, Any]]:
        return list(self.pitfalls)

    def search_examples(self, query: str) -> list[dict[str, Any]]:
        return list(self.examples)


@pytest.fixture()
def generic_warehouse(tmp_path: Path) -> WarehouseConfig:
    """Create a generic non-Olist DuckDB + semantic_dict.json for testing."""
    db_path = tmp_path / "generic_dw.duckdb"
    sem_path = tmp_path / "semantic_dict.json"
    lineage_path = tmp_path / "lineage.json"
    quality_path = tmp_path / "quality_report.json"

    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE sales_events (
                event_id INTEGER PRIMARY KEY,
                event_date DATE,
                region VARCHAR,
                channel VARCHAR,
                revenue DOUBLE,
                is_delayed INTEGER
            );
            INSERT INTO sales_events VALUES
                -- Baseline 2026-10: North (200 rev, 1/2 delayed=50%), South (100 rev, 0/2 delayed=0%), East (100 rev, 0/1 delayed=0%)
                -- Total 2026-10: rev=400, delayed=1/5=20%
                (1, DATE '2026-10-05', 'North', 'Online', 120.0, 1),
                (2, DATE '2026-10-12', 'North', 'Retail',  80.0, 0),
                (3, DATE '2026-10-15', 'South', 'Online',  60.0, 0),
                (4, DATE '2026-10-20', 'South', 'Retail',  40.0, 0),
                (5, DATE '2026-10-25', 'East',  'Online', 100.0, 0),

                -- Target 2026-11: North (300 rev, 2/3 delayed=66.7%), South (150 rev, 1/2 delayed=50%), West (50 rev, 1/1 delayed=100%, new slice!)
                -- East disappeared in 2026-11!
                -- Total 2026-11: rev=500, delayed=4/6=66.6667%
                (6,  DATE '2026-11-02', 'North', 'Online', 180.0, 1),
                (7,  DATE '2026-11-08', 'North', 'Online',  70.0, 1),
                (8,  DATE '2026-11-12', 'North', 'Retail',  50.0, 0),
                (9,  DATE '2026-11-16', 'South', 'Online',  90.0, 1),
                (10, DATE '2026-11-20', 'South', 'Retail',  60.0, 0),
                (11, DATE '2026-11-24', 'West',  'Online',  50.0, 1);
            """
        )
    finally:
        con.close()

    semantic_dict = {
        "version": "1.0",
        "tables": {
            "sales_events": {
                "role": "fact",
                "grain": "event",
                "primary_key": "event_id",
            }
        },
        "metrics": [
            {
                "name": "total_revenue",
                "display_name": "总营收",
                "synonyms": ["营收", "revenue"],
                "description": "总销售收入",
                "sql_expression": "SUM(revenue)",
                "base_table": "sales_events",
                "granularity": "event",
                "metric_type": "additive",
                "drill_down_dimensions": ["region", "channel"],
            },
            {
                "name": "delay_rate_pct",
                "display_name": "履约延误率(%)",
                "synonyms": ["延误占比"],
                "description": "延误事件占总事件的百分比",
                "sql_expression": "100.0 * SUM(is_delayed) / NULLIF(COUNT(*), 0)",
                "base_table": "sales_events",
                "granularity": "event",
                "metric_type": "ratio",
                "drill_down_dimensions": ["region", "channel"],
            },
            {
                "name": "gmv_placed",
                "display_name": "下单成交额 (Placed GMV)",
                "synonyms": ["GMV", "成交额"],
                "description": "下单口径成交额",
                "sql_expression": "SUM(revenue)",
                "base_table": "sales_events",
                "metric_type": "additive",
                "ambiguity_group": "成交额 / GMV",
                "caliber": "下单口径",
                "caliber_keywords": ["下单", "placed"],
            },
            {
                "name": "gmv_paid",
                "display_name": "支付确认成交额 (Paid GMV)",
                "synonyms": ["GMV", "成交额"],
                "description": "支付口径成交额",
                "sql_expression": "SUM(revenue)",
                "base_table": "sales_events",
                "metric_type": "additive",
                "ambiguity_group": "成交额 / GMV",
                "caliber": "支付口径",
                "caliber_keywords": ["支付", "paid"],
            },
        ],
        "granularity_rules": [],
    }
    sem_path.write_text(json.dumps(semantic_dict, ensure_ascii=False, indent=2), encoding="utf-8")
    lineage_path.write_text(json.dumps({"nodes": [], "edges": []}), encoding="utf-8")
    quality_path.write_text(json.dumps({"summary": {"passed": 1}, "checks": []}), encoding="utf-8")

    return WarehouseConfig(
        duckdb_path=str(db_path),
        semantic_dict_path=str(sem_path),
        lineage_path=str(lineage_path),
        quality_report_path=str(quality_path),
        max_query_limit=500,
        max_retries=2,
    )


def test_disambiguator_triggers_and_remembers() -> None:
    disamb = MetricDisambiguator()
    evo = InMemoryEvolutionStore()

    # 1. Ambiguous GMV question triggers clarification
    res1 = disamb.analyze("上个月GMV是多少？")
    assert res1.needs_clarification is True
    assert len(res1.options) == 3
    assert "下单" in res1.clarification_question
    assert "支付" in res1.clarification_question
    assert "签收" in res1.clarification_question

    # 2. Ambiguous delay rate question triggers clarification
    res_delay = disamb.analyze("最近延误率上升了吗？")
    assert res_delay.needs_clarification is True
    assert len(res_delay.options) == 2

    # 3. Specific caliber skips clarification
    res_clear = disamb.analyze("上个月商户备货延误率是多少？")
    assert res_clear.needs_clarification is False
    assert res_clear.resolved_metric == "seller_prep_delay_rate"

    # 4. User confirms option 2 with "记住" -> saves term memory
    chosen = disamb.resolve_clarification(res1, "选2，以后都按这个口径记住", evolution_store=evo)
    assert chosen is not None
    assert chosen.metric_name == "gmv_paid"
    assert len(evo.terms) == 1

    # 5. Next time, injected term memory resolves ambiguity automatically
    res2 = disamb.analyze("本月GMV是多少？", resolved_memories=evo.search_terms("GMV"))
    assert res2.needs_clarification is False
    assert res2.resolved_metric == "gmv_paid"


def test_additive_attribution_conservation(generic_warehouse: WarehouseConfig) -> None:
    res = run_attribution(
        config=generic_warehouse,
        metric_name="total_revenue",
        baseline_period="2026-10",
        target_period="2026-11",
        top_k=10,
    )
    assert res["status"] == "ok"
    assert res["metric_type"] == "additive"
    assert res["baseline_value"] == pytest.approx(400.0)
    assert res["target_value"] == pytest.approx(500.0)
    assert res["delta"] == pytest.approx(100.0)

    for dim_summary in res["dimension_ranking"]:
        assert dim_summary["conservation_diff"] < 1e-9
        slices = res["dimension_drivers"][dim_summary["dimension"]]
        assert sum(s["delta"] for s in slices) == pytest.approx(res["delta"], abs=1e-9)
        assert sum(s["contribution_pct"] for s in slices) == pytest.approx(100.0, abs=1e-3)

    assert "total_revenue" in res["conclusion"]


def test_ratio_attribution_conservation_and_delegation(generic_warehouse: WarehouseConfig) -> None:
    # Call via mcp_server.attribution.run_metric_attribution to verify delegation
    res = run_metric_attribution(
        config=generic_warehouse,
        metric_name="delay_rate_pct",
        baseline_period="2026-10",
        target_period="2026-11",
        top_k=10,
    )
    assert res["status"] == "ok"
    assert res["metric_type"] == "ratio"
    # Baseline: 1/5 * 100 = 20.0; Target: 4/6 * 100 = 66.666667
    assert res["baseline_value"] == pytest.approx(20.0, abs=1e-6)
    assert res["target_value"] == pytest.approx(200.0 / 3.0, abs=1e-6)
    expected_delta = (200.0 / 3.0) - 20.0
    assert res["delta"] == pytest.approx(expected_delta, abs=1e-6)

    # Overall numerator + denominator effect conservation
    assert (res["numerator_effect"] + res["denominator_effect"]) == pytest.approx(
        res["delta"], abs=1e-9
    )

    # Dimensional rate_effect + mix_shift_effect conservation (including new/disappeared slices!)
    for dim_summary in res["dimension_ranking"]:
        assert dim_summary["conservation_diff"] < 1e-9
        slices = res["dimension_drivers"][dim_summary["dimension"]]
        total_slice_effect = sum(s["rate_effect"] + s["mix_shift_effect"] for s in slices)
        assert total_slice_effect == pytest.approx(res["delta"], abs=1e-9)

    assert "分子效应" in res["conclusion"]
    assert "分母效应" in res["conclusion"]


def test_llm_config_env_loading(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)

    cfg_off = LLMConfig.from_env()
    assert cfg_off.is_configured is False
    assert cfg_off.provider == "offline"

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-test")
    cfg_ds = LLMConfig.from_env()
    assert cfg_ds.is_configured is True
    assert cfg_ds.provider == "deepseek"
    assert cfg_ds.model == "deepseek-chat"
    assert "deepseek" in (cfg_ds.base_url or "")

    monkeypatch.setenv("COMMAND_CODE_API_KEY", "sk-cc-test")
    cfg_cc = LLMConfig.from_env()
    assert cfg_cc.is_configured is True
    assert cfg_cc.provider == "command_code"
    assert cfg_cc.base_url == "https://api.commandcode.ai/provider/v1"


def test_fetch_available_models(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.client import fetch_available_models

    # 1. Unconfigured key -> clear message
    off_models, off_err = fetch_available_models(LLMConfig(api_key=None))
    assert off_models == []
    assert off_err is not None

    # 2. Mocked Command Code /models endpoint
    class _MockResp:
        def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
            self._payload = payload
            self.status_code = status

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                import httpx
                req = httpx.Request("GET", "https://api.commandcode.ai/provider/v1/models")
                resp = httpx.Response(self.status_code, request=req)
                raise httpx.HTTPStatusError("err", request=req, response=resp)

        def json(self) -> dict[str, Any]:
            return self._payload

    captured: dict[str, Any] = {}

    def _fake_get(url: str, headers: dict[str, str], timeout: float) -> _MockResp:
        captured["url"] = url
        captured["auth"] = headers.get("Authorization")
        return _MockResp({"data": [{"id": "gpt-4o-mini"}, {"id": "claude-3-7-sonnet"}, {"id": "gpt-4o-mini"}]})

    monkeypatch.setattr("agent.client.httpx.get", _fake_get)
    models, err = fetch_available_models(
        LLMConfig(api_key="sk-cc-demo", base_url="https://api.commandcode.ai/provider/v1", provider="command_code")
    )
    assert err is None
    assert models == ["claude-3-7-sonnet", "gpt-4o-mini"]
    assert captured["url"] == "https://api.commandcode.ai/provider/v1/models"
    assert captured["auth"] == "Bearer sk-cc-demo"

    # 3. HTTP error -> graceful message
    monkeypatch.setattr(
        "agent.client.httpx.get",
        lambda *args, **kwargs: _MockResp({}, status=401),
    )
    err_models, err_msg = fetch_available_models(LLMConfig(api_key="bad-key"))
    assert err_models == []
    assert "401" in (err_msg or "")


def test_agent_client_end_to_end_offline_hook(generic_warehouse: WarehouseConfig) -> None:
    evo = InMemoryEvolutionStore()

    def offline_hook(stage: str, payload: dict[str, Any]) -> str:
        if stage == "generate_sql":
            # Intentionally use a nonexistent column first to test self-healing retry!
            return "SELECT region, SUM(nonexistent_col) AS rev FROM sales_events GROUP BY 1"
        if stage == "repair_sql":
            assert "nonexistent_col" in payload["correction_prompt"]
            return "SELECT region, SUM(revenue) AS rev FROM sales_events GROUP BY 1 ORDER BY rev DESC"
        if stage == "summarize":
            return f"已查询完成，共 {payload['row_count']} 个区域。"
        return ""

    client = DataAgentClient(
        config=generic_warehouse,
        llm_hook=offline_hook,
        evolution_store=evo,
    )

    # Step 1: Ambiguous question -> triggers clarification
    turn1 = client.ask("各区域成交额是多少？")
    assert turn1.status == "needs_clarification"
    assert turn1.disambiguation is not None
    assert len(turn1.disambiguation.options) == 2  # From semantic_dict gmv_placed & gmv_paid

    # Step 2: Clarify + remember -> executes SQL with bounded retry and returns structured answer
    turn2 = client.ask(
        "各区域成交额是多少？",
        pending_disambiguation=turn1.disambiguation,
        clarification_reply="2，以后默认按支付口径记住",
    )
    assert turn2.status == "ok"
    assert turn2.attempts_used == 2
    assert turn2.row_count == 4
    assert "LIMIT 500" in (turn2.sql or "")
    assert len(evo.terms) == 1
    assert "sales_events" in turn2.tables_recalled

    # Step 3: Attribution intent routed through MCP run_attribution
    turn3 = client.ask(
        "为什么 2026-11 履约延误率上升了？",
        attribution_params={
            "metric_name": "delay_rate_pct",
            "baseline_period": "2026-10",
            "target_period": "2026-11",
        },
    )
    assert turn3.status == "ok"
    assert turn3.intent == "attribution"
    assert turn3.attribution is not None
    assert turn3.attribution["metric_type"] == "ratio"


def test_mcp_warehouse_adapter_tools(generic_warehouse: WarehouseConfig) -> None:
    adapter = MCPWarehouseAdapter(generic_warehouse)
    metrics = adapter.search_metrics("revenue")
    assert metrics["count"] >= 1
    schema = adapter.get_schema_and_joins(["sales_events"])
    assert "sales_events" in schema["tables"]
    qres = adapter.execute_safe_query("SELECT COUNT(*) AS cnt FROM sales_events")
    assert qres["success"] is True
    assert qres["rows"][0]["cnt"] == 11


def test_real_evolution_store_integration(
    generic_warehouse: WarehouseConfig, tmp_path: Path
) -> None:
    from mcp_server.evolution_store import EvolutionStore

    evo_path = tmp_path / "evolution_store.json"
    real_evo = EvolutionStore(store_path=evo_path, config=generic_warehouse)

    def offline_hook(stage: str, payload: dict[str, Any]) -> str:
        if stage == "generate_sql":
            return "SELECT region, SUM(revenue) AS rev FROM sales_events GROUP BY 1"
        if stage == "summarize":
            return "查询完成"
        return ""

    client = DataAgentClient(
        config=generic_warehouse,
        llm_hook=offline_hook,
        evolution_store=real_evo,
    )

    # Turn 1: Ambiguous GMV triggers clarification
    t1 = client.ask("各区域成交额是多少？")
    assert t1.status == "needs_clarification"
    assert t1.disambiguation is not None

    # Turn 2: Confirm option 2 and remember in real EvolutionStore
    t2 = client.ask(
        "各区域成交额是多少？",
        pending_disambiguation=t1.disambiguation,
        clarification_reply="2，以后记住",
    )
    assert t2.status == "ok"
    assert real_evo.get_current_version() >= 1

    # Turn 3: New ambiguous query now auto-resolves via EvolutionStore terminology memory!
    t3 = client.ask("再查一下本月成交额")
    assert t3.status == "ok"
    assert len(t3.evolution_context["terms"]) >= 1
