"""Unit and integration tests for generic MCP server, guardrails, profiler, metrics store, and retry engine."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import duckdb
import pytest

from eval.question_bank import QuestionBank, QuestionVerificationError
from mcp_server.config import GranularityRule, WarehouseConfig, load_config
from mcp_server.evolution_store import EvolutionStore, EvolutionValidationError
from mcp_server.guardrails import validate_and_rewrite_sql
from mcp_server.metrics_store import MetricValidationError, MetricsStore
from mcp_server.profiler import profile_duckdb
from mcp_server.retry_engine import execute_with_retry
from mcp_server.server import create_server


@pytest.fixture()
def temp_warehouse(tmp_path: Path) -> tuple[WarehouseConfig, Path]:
    """Create a generic temporary DuckDB warehouse and metadata files."""
    db_path = tmp_path / "warehouse.duckdb"
    sem_path = tmp_path / "semantic_dict.json"
    lineage_path = tmp_path / "lineage.json"
    quality_path = tmp_path / "quality_report.json"

    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE dim_accounts (
                account_id VARCHAR PRIMARY KEY,
                segment VARCHAR,
                region VARCHAR,
                created_at DATE
            );
            INSERT INTO dim_accounts VALUES
                ('acc_1', 'enterprise', 'north', DATE '2025-01-01'),
                ('acc_2', 'smb', 'south', DATE '2025-02-01'),
                ('acc_3', 'enterprise', 'east', DATE '2025-03-01');

            CREATE TABLE fct_transactions (
                tx_id VARCHAR PRIMARY KEY,
                account_id VARCHAR,
                tx_date DATE,
                status VARCHAR,
                channel VARCHAR,
                amount DOUBLE
            );
            INSERT INTO fct_transactions VALUES
                ('tx_1', 'acc_1', DATE '2026-01-10', 'completed', 'web', 100.0),
                ('tx_2', 'acc_1', DATE '2026-01-15', 'completed', 'mobile', 150.0),
                ('tx_3', 'acc_2', DATE '2026-01-20', 'canceled', 'web', 50.0),
                ('tx_4', 'acc_1', DATE '2026-02-05', 'completed', 'web', 300.0),
                ('tx_5', 'acc_3', DATE '2026-02-12', 'completed', 'api', 200.0);

            CREATE TABLE fct_line_items (
                line_id VARCHAR PRIMARY KEY,
                tx_id VARCHAR,
                sku VARCHAR,
                item_amount DOUBLE
            );
            INSERT INTO fct_line_items VALUES
                ('li_1', 'tx_1', 'sku_a', 60.0),
                ('li_2', 'tx_1', 'sku_b', 40.0),
                ('li_3', 'tx_2', 'sku_a', 150.0);

            CREATE TABLE fct_settlements (
                settlement_id VARCHAR PRIMARY KEY,
                tx_id VARCHAR,
                method VARCHAR,
                settled_amount DOUBLE
            );
            INSERT INTO fct_settlements VALUES
                ('st_1', 'tx_1', 'card', 50.0),
                ('st_2', 'tx_1', 'wallet', 50.0),
                ('st_3', 'tx_2', 'card', 150.0);
            """
        )
    finally:
        con.close()

    semantic_dict = {
        "version": "1.0",
        "tables": {
            "dim_accounts": {"role": "dimension", "grain": "account", "primary_key": "account_id"},
            "fct_transactions": {"role": "fact", "grain": "transaction", "primary_key": "tx_id"},
            "fct_line_items": {"role": "fact", "grain": "line_item", "primary_key": "line_id"},
            "fct_settlements": {"role": "fact", "grain": "settlement", "primary_key": "settlement_id"},
        },
        "joins": [
            {
                "left": "fct_transactions",
                "right": "dim_accounts",
                "on": "fct_transactions.account_id = dim_accounts.account_id",
            }
        ],
        "granularity_rules": [
            {
                "left_grain": "line_item",
                "right_grain": "settlement",
                "reason": "Direct join between line_item and settlement grains causes many-to-many fan-out.",
                "suggestion": "Pre-aggregate fct_settlements by tx_id in a CTE before joining fct_line_items.",
            }
        ],
        "metrics": [
            {
                "name": "completed_revenue",
                "display_name": "Completed Revenue",
                "synonyms": ["gmv", "revenue", "成交额"],
                "sql_expression": "SUM(amount)",
                "base_table": "fct_transactions",
                "granularity": "transaction",
                "filter_condition": "status = 'completed'",
                "metric_type": "additive",
                "drill_down_dimensions": ["channel", "status"],
            }
        ],
    }
    sem_path.write_text(json.dumps(semantic_dict, indent=2), encoding="utf-8")

    lineage = {
        "nodes": [
            {"id": "dim_accounts", "type": "table"},
            {"id": "fct_transactions", "type": "table"},
            {"id": "fct_line_items", "type": "table"},
        ],
        "edges": [
            {"source": "dim_accounts", "target": "fct_transactions", "relationship": "fk_join"},
            {"source": "fct_transactions", "target": "fct_line_items", "relationship": "fk_join"},
        ],
    }
    lineage_path.write_text(json.dumps(lineage, indent=2), encoding="utf-8")

    quality = {
        "summary": {"total": 3, "passed": 2, "failed": 1},
        "checks": [
            {"table": "fct_transactions", "check": "unique_tx_id", "status": "pass"},
            {"table": "fct_transactions", "check": "not_null_amount", "status": "pass"},
            {"table": "fct_settlements", "check": "settled_match", "status": "fail"},
        ],
    }
    quality_path.write_text(json.dumps(quality, indent=2), encoding="utf-8")

    cfg = WarehouseConfig(
        duckdb_path=str(db_path),
        semantic_dict_path=str(sem_path),
        lineage_path=str(lineage_path),
        quality_report_path=str(quality_path),
        max_query_limit=500,
        max_retries=2,
    )
    return cfg, tmp_path


# --- 0202: Guardrails Tests ---


@pytest.mark.parametrize(
    "bad_sql",
    [
        "DROP TABLE fct_transactions",
        "DELETE FROM fct_transactions WHERE tx_id = 'tx_1'",
        "UPDATE fct_transactions SET amount = 0",
        "INSERT INTO dim_accounts VALUES ('a', 'b', 'c', DATE '2025-01-01')",
        "ALTER TABLE dim_accounts ADD COLUMN x INT",
        "COPY fct_transactions TO 'out.csv'",
        "ATTACH 'other.duckdb' AS other_db",
        "SELECT 1; DROP TABLE fct_transactions",
        "SELECT * INTO new_tbl FROM fct_transactions",
        "",
    ],
)
def test_guardrails_blocks_unsafe_sql(temp_warehouse: tuple[WarehouseConfig, Path], bad_sql: str) -> None:
    cfg, _ = temp_warehouse
    res = validate_and_rewrite_sql(bad_sql, cfg)
    assert res.allowed is False
    assert res.error


def test_guardrails_limit_injection_and_clamping(temp_warehouse: tuple[WarehouseConfig, Path]) -> None:
    cfg, _ = temp_warehouse

    # Auto-inject LIMIT 500
    r1 = validate_and_rewrite_sql("SELECT * FROM fct_transactions", cfg)
    assert r1.allowed is True
    assert r1.limit_applied == 500
    assert "LIMIT 500" in (r1.rewritten_sql or "").upper()

    # Clamp LIMIT 2000 -> 500
    r2 = validate_and_rewrite_sql("SELECT * FROM fct_transactions LIMIT 2000", cfg)
    assert r2.allowed is True
    assert r2.was_clamped is True
    assert r2.limit_applied == 500
    assert "LIMIT 500" in (r2.rewritten_sql or "").upper()

    # Preserve LIMIT 10 <= 500
    r3 = validate_and_rewrite_sql("WITH t AS (SELECT * FROM fct_transactions) SELECT * FROM t LIMIT 10", cfg)
    assert r3.allowed is True
    assert r3.was_clamped is False
    assert r3.limit_applied == 10


def test_guardrails_granularity_conflict_and_cte_aggregation(
    temp_warehouse: tuple[WarehouseConfig, Path],
) -> None:
    cfg, _ = temp_warehouse

    # Direct many-to-many join must be blocked
    bad_join = """
    SELECT li.tx_id, li.item_amount, st.settled_amount
    FROM fct_line_items li
    JOIN fct_settlements st ON li.tx_id = st.tx_id
    """
    r_bad = validate_and_rewrite_sql(bad_join, cfg)
    assert r_bad.allowed is False
    assert "granularity conflict" in (r_bad.error or "").lower()
    assert r_bad.fix_hint

    # Unaggregated CTE still carries raw grain -> blocked
    bad_cte = """
    WITH raw_st AS (SELECT tx_id, settled_amount FROM fct_settlements)
    SELECT li.tx_id, li.item_amount, raw_st.settled_amount
    FROM fct_line_items li
    JOIN raw_st ON li.tx_id = raw_st.tx_id
    """
    r_bad_cte = validate_and_rewrite_sql(bad_cte, cfg)
    assert r_bad_cte.allowed is False

    # Pre-aggregated CTE -> allowed
    good_cte = """
    WITH agg_st AS (
        SELECT tx_id, SUM(settled_amount) AS total_settled
        FROM fct_settlements
        GROUP BY tx_id
    )
    SELECT li.tx_id, li.item_amount, agg_st.total_settled
    FROM fct_line_items li
    JOIN agg_st ON li.tx_id = agg_st.tx_id
    """
    r_good = validate_and_rewrite_sql(good_cte, cfg)
    assert r_good.allowed is True


# --- 0203: Profiler Tests ---


def test_cold_start_profiler(temp_warehouse: tuple[WarehouseConfig, Path]) -> None:
    cfg, tmp_path = temp_warehouse
    draft_out = tmp_path / "draft_semantic.json"
    prof = profile_duckdb(cfg.duckdb_path, output_path=draft_out)

    assert prof["table_count"] == 4
    assert draft_out.exists()

    tx_prof = prof["tables"]["fct_transactions"]
    assert tx_prof["row_count"] == 5
    assert "tx_id" in tx_prof["pk_candidates"]
    assert tx_prof["role"] == "fact"
    assert "tx_date" in tx_prof["time_ranges"]
    assert set(tx_prof["enum_values"]["status"]) == {"canceled", "completed"}
    assert any(
        fk["column"] == "account_id" and fk["references_table"] == "dim_accounts"
        for fk in tx_prof["fk_candidates"]
    )

    acc_prof = prof["tables"]["dim_accounts"]
    assert acc_prof["role"] == "dimension"
    assert "account_id" in acc_prof["pk_candidates"]

    draft_metrics = prof["draft_semantic_dict"]["metrics"]
    assert len(draft_metrics) > 0
    assert any(m["base_table"] == "fct_transactions" for m in draft_metrics)


# --- 0204: Metrics Store & Lineage Registration Tests ---


def test_metrics_store_validation_and_lineage(temp_warehouse: tuple[WarehouseConfig, Path]) -> None:
    cfg, _ = temp_warehouse
    store = MetricsStore(cfg)

    # Valid ratio metric (using Chinese label "比率型")
    res = store.upsert_metric(
        {
            "name": "completion_rate",
            "display_name": "Completion Rate",
            "synonyms": ["完成率", "tx completion"],
            "sql_expression": "SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) * 1.0 / COUNT(*)",
            "base_table": "fct_transactions",
            "granularity": "transaction",
            "filter_condition": "amount > 0",
            "metric_type": "比率型",
            "drill_down_dimensions": ["channel"],
        }
    )
    assert res["status"] == "created"
    assert res["metric"]["metric_type"] == "ratio"
    dep_cols = {d["column"] for d in res["upstream_dependencies"]}
    assert {"status", "amount", "channel"}.issubset(dep_cols)

    # Verify lineage.json was updated in real time
    lineage = json.loads(Path(cfg.lineage_path).read_text(encoding="utf-8"))
    node_ids = {n["id"] for n in lineage["nodes"]}
    assert "metric.completion_rate" in node_ids
    metric_edges = [e for e in lineage["edges"] if e["target"] == "metric.completion_rate"]
    assert len(metric_edges) >= 3

    # Invalid column must fail DuckDB EXPLAIN validation
    with pytest.raises(MetricValidationError):
        store.upsert_metric(
            {
                "name": "bad_metric",
                "sql_expression": "SUM(non_existent_col)",
                "base_table": "fct_transactions",
                "metric_type": "累加型",
            }
        )


# --- 0205: Retry Engine Tests ---


def test_retry_engine_recovers_from_error_and_empty_result(
    temp_warehouse: tuple[WarehouseConfig, Path],
) -> None:
    cfg, _ = temp_warehouse

    # Case 1: Execution error (wrong column 'total_amt') -> corrected on retry 1
    def fix_column(prompt: str, attempt: int, diag: dict) -> str:
        assert "amount" in prompt
        return "SELECT channel, SUM(amount) AS rev FROM fct_transactions GROUP BY channel"

    res1 = execute_with_retry(
        "SELECT channel, SUM(total_amt) AS rev FROM fct_transactions GROUP BY channel",
        cfg,
        regenerate_fn=fix_column,
    )
    assert res1["success"] is True
    assert res1["attempts_used"] == 2
    assert len(res1["trace"]) == 2
    assert res1["trace"][0]["status"] == "execution_error"
    assert res1["trace"][1]["status"] == "success"

    # Case 2: Empty result anomaly ('COMPLEET') -> samples real enums -> corrected on retry 1
    def fix_enum(prompt: str, attempt: int, diag: dict) -> str:
        assert "completed" in prompt
        return "SELECT COUNT(*) AS cnt FROM fct_transactions WHERE status = 'completed'"

    res2 = execute_with_retry(
        "SELECT COUNT(*) AS cnt FROM fct_transactions WHERE status = 'COMPLEET'",
        cfg,
        regenerate_fn=fix_enum,
        treat_empty_as_anomaly=True,
    )
    # Note: COUNT(*) returns 1 row with 0; test an empty rowset query instead
    res2_empty = execute_with_retry(
        "SELECT tx_id FROM fct_transactions WHERE status = 'COMPLEET'",
        cfg,
        regenerate_fn=fix_enum,
        treat_empty_as_anomaly=True,
    )
    assert res2["success"] is True
    assert res2_empty["success"] is True
    assert res2_empty["attempts_used"] == 2
    assert res2_empty["trace"][0]["status"] == "empty_result_anomaly"

    # Case 3: Bounded retries (max 2 retries = 3 total attempts)
    always_fail_calls = 0

    def always_bad(prompt: str, attempt: int, diag: dict) -> str:
        nonlocal always_fail_calls
        always_fail_calls += 1
        return "SELECT bad_col FROM fct_transactions"

    res3 = execute_with_retry(
        "SELECT bad_col FROM fct_transactions",
        cfg,
        regenerate_fn=always_bad,
    )
    assert res3["success"] is False
    assert res3["attempts_used"] == 3
    assert always_fail_calls == 2
    assert len(res3["trace"]) == 3


# --- 0201: FastMCP Server & Config Tests ---


def test_mcp_server_six_tools_and_env_config(
    temp_warehouse: tuple[WarehouseConfig, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _ = temp_warehouse

    # Verify env loading works
    monkeypatch.setenv("WAREHOUSE_DUCKDB_PATH", cfg.duckdb_path)
    monkeypatch.setenv("WAREHOUSE_SEMANTIC_DICT_PATH", cfg.semantic_dict_path)
    monkeypatch.setenv("WAREHOUSE_LINEAGE_PATH", cfg.lineage_path)
    monkeypatch.setenv("WAREHOUSE_QUALITY_REPORT_PATH", cfg.quality_report_path)
    loaded = load_config()
    assert loaded.duckdb_path == cfg.duckdb_path

    server = create_server(cfg)

    async def _run_tools() -> None:
        tools = await server.list_tools()
        tool_names = {t.name for t in tools}
        assert tool_names == {
            "search_metrics",
            "get_schema_and_joins",
            "execute_safe_query",
            "analyze_lineage_impact",
            "get_quality_report",
            "run_attribution",
        }

        m_res = await server.call_tool("search_metrics", {"query": "gmv"})
        m_data = m_res.structured_content
        assert m_data["count"] == 1
        assert m_data["metrics"][0]["name"] == "completed_revenue"

        s_res = await server.call_tool("get_schema_and_joins", {})
        s_data = s_res.structured_content
        assert s_data["table_count"] == 4
        assert "fct_transactions" in s_data["tables"]

        q_res = await server.call_tool(
            "execute_safe_query",
            {"sql": "SELECT status, COUNT(*) AS cnt FROM fct_transactions GROUP BY status"},
        )
        q_data = q_res.structured_content
        assert q_data["success"] is True
        assert q_data["row_count"] == 2

        l_res = await server.call_tool(
            "analyze_lineage_impact",
            {"target": "fct_transactions", "direction": "both"},
        )
        l_data = l_res.structured_content
        assert "dim_accounts" in l_data["upstream_nodes"]
        assert "fct_line_items" in l_data["downstream_nodes"]

        qr_res = await server.call_tool("get_quality_report", {"status_filter": "fail"})
        qr_data = qr_res.structured_content
        assert qr_data["total_matched"] == 1
        assert qr_data["checks"][0]["table"] == "fct_settlements"

        attr_res = await server.call_tool(
            "run_attribution",
            {
                "metric_name": "completed_revenue",
                "baseline_period": "2026-01",
                "target_period": "2026-02",
            },
        )
        attr_data = attr_res.structured_content
        assert attr_data["status"] == "ok"
        assert attr_data["baseline_value"] == 250.0
        assert attr_data["target_value"] == 500.0
        assert attr_data["delta"] == 250.0

    asyncio.run(_run_tools())


# --- Real Olist Warehouse Integration Tests ---


def test_real_olist_warehouse_mcp_integration() -> None:
    """Verify MCP server + guardrails + lineage + quality + attribution against real olist_dw.duckdb."""
    cfg = WarehouseConfig()
    if not Path(cfg.duckdb_path).exists():
        pytest.skip("Real olist_dw.duckdb not present")

    server = create_server(cfg)

    async def _run_real() -> None:
        # 1. Search core Olist metrics
        m_res = await server.call_tool("search_metrics", {"query": "成交额"})
        m_names = {m["name"] for m in m_res.structured_content["metrics"]}
        assert {"placed_gmv", "approved_gmv", "delivered_gmv"}.issubset(m_names)

        # 2. Guardrail blocks unaggregated order_items JOIN order_payments
        bad_res = await server.call_tool(
            "execute_safe_query",
            {
                "sql": (
                    "SELECT oi.order_id, oi.price, op.payment_value "
                    "FROM staging.stg_order_items oi "
                    "JOIN staging.stg_order_payments op ON oi.order_id = op.order_id"
                )
            },
        )
        assert bad_res.structured_content["success"] is False
        assert "granularity conflict" in bad_res.structured_content["error"].lower()

        # 3. Safe query on marts.fct_orders succeeds
        ok_res = await server.call_tool(
            "execute_safe_query",
            {
                "sql": (
                    "SELECT COUNT(*) AS orders_cnt, ROUND(SUM(placed_gmv), 2) AS gmv "
                    "FROM marts.fct_orders"
                )
            },
        )
        assert ok_res.structured_content["success"] is True
        assert ok_res.structured_content["rows"][0]["orders_cnt"] == 99441

        # 4. Lineage impact on marts.fct_orders (dict-keyed lineage.json)
        lin_res = await server.call_tool(
            "analyze_lineage_impact",
            {"target": "marts.fct_orders", "direction": "both"},
        )
        assert "staging.stg_orders" in lin_res.structured_content["upstream_nodes"]

        # 5. Quality report summary
        qr_res = await server.call_tool("get_quality_report", {"status_filter": "pass"})
        assert qr_res.structured_content["summary"]["all_passed"] is True
        assert qr_res.structured_content["total_matched"] == 83

        # 6. Attribution on placed_gmv
        attr_res = await server.call_tool(
            "run_attribution",
            {
                "metric_name": "placed_gmv",
                "baseline_period": "2026-09",
                "target_period": "2026-10",
            },
        )
        assert attr_res.structured_content["status"] == "ok"
        assert attr_res.structured_content["baseline_value"] > 0

    asyncio.run(_run_real())


# --- 0304 & 0305: Evolution Store Tests ---


def test_evolution_store_memory_promotion_and_rollback(
    temp_warehouse: tuple[WarehouseConfig, Path],
) -> None:
    cfg, tmp_path = temp_warehouse
    evo = EvolutionStore(store_path=tmp_path / "evolution.json", config=cfg)

    # 1. User-confirmed terminology
    t1 = evo.remember_terminology(
        "大客户",
        "segment = 'enterprise'",
        target_type="filter",
        confirmed_by_user=True,
    )
    assert t1["version"] == 1

    # Unconfirmed terminology must be rejected
    with pytest.raises(EvolutionValidationError):
        evo.remember_terminology("小客户", "segment = 'smb'", confirmed_by_user=False)

    # 2. Table pitfall from self-healing trace
    p1 = evo.record_pitfall(
        "fct_transactions",
        "Use lowercase 'completed' for status instead of 'COMPLETED'.",
        error_pattern="empty_result_anomaly",
        fix_guidance="Filter status = 'completed'",
    )
    assert p1["version"] == 2

    # 3. Few-shot promotion requires high score AND guardrails pass
    with pytest.raises(EvolutionValidationError):
        evo.promote_few_shot("bad score", "SELECT * FROM fct_transactions", score=0.5)

    with pytest.raises(EvolutionValidationError):
        evo.promote_few_shot("unsafe sql", "DROP TABLE fct_transactions", score=0.99)

    f1 = evo.promote_few_shot(
        "Revenue by channel",
        "SELECT channel, SUM(amount) AS rev FROM fct_transactions GROUP BY channel",
        score=0.95,
        tags=["revenue"],
    )
    assert f1["version"] == 3
    assert "LIMIT 500" in f1["payload"]["sql"].upper()

    # Prompt context injection
    ctx = evo.get_prompt_context(query="revenue", tables=["fct_transactions"])
    assert len(ctx["terminology"]) == 1
    assert len(ctx["pitfalls"]) == 1
    assert len(ctx["few_shots"]) == 1

    # 4. Update terminology & one-click rollback restores previous state
    evo.remember_terminology("大客户", "segment = 'vip'", target_type="filter", confirmed_by_user=True)
    assert evo.get_current_version() == 4
    rb1 = evo.rollback_entry("term:大客户")
    assert rb1["restored_state"]["payload"]["canonical_target"] == "segment = 'enterprise'"

    # Rollback newly added pitfall removes it from active entries
    rb2 = evo.rollback_entry(p1["entry_id"])
    assert rb2["restored_state"] is None
    assert evo.list_entries(kind="pitfall") == []


# --- 0403 & 0404: Question Bank Tests ---


def test_question_bank_crud_snapshot_and_conversation_export(
    temp_warehouse: tuple[WarehouseConfig, Path],
) -> None:
    cfg, tmp_path = temp_warehouse
    qb = QuestionBank(
        bank_path=tmp_path / "question_bank.json",
        duckdb_path=cfg.duckdb_path,
        config=cfg,
    )

    # 1. Add custom question -> live DuckDB verification & snapshot freeze
    q1 = qb.add_question(
        question="Total completed revenue by channel",
        business_stage="分期支付",
        question_type="口径反问",
        expected_sql="SELECT channel, SUM(amount) AS rev FROM fct_transactions WHERE status = 'completed' GROUP BY channel ORDER BY channel",
        expected_tables=["fct_transactions"],
    )
    assert q1["snapshot"] is not None
    assert q1["snapshot"]["row_count"] == 3

    # Invalid SQL or non-existent column must fail verification
    with pytest.raises(QuestionVerificationError):
        qb.add_question(
            question="Broken query",
            business_stage="分期支付",
            question_type="防膨胀连表",
            expected_sql="SELECT bad_col FROM fct_transactions",
        )

    # 2. Filter & Update
    filtered = qb.list_questions(business_stage="分期支付", question_type="口径反问")
    assert len(filtered) == 1
    updated = qb.update_question(
        q1["id"],
        expected_sql="SELECT SUM(amount) AS total_rev FROM fct_transactions WHERE status = 'completed'",
    )
    assert updated["snapshot"]["row_count"] == 1
    assert updated["snapshot"]["rows"][0]["total_rev"] == 750.0

    # 3. Conversation one-click export: correct -> regression_guard
    reg = qb.save_from_conversation(
        question="Count transactions by status",
        is_correct=True,
        generated_sql="SELECT status, COUNT(*) AS cnt FROM fct_transactions GROUP BY status",
        business_stage="售后评价",
    )
    assert reg["status"] == "regression_guard"
    assert reg["snapshot"]["row_count"] == 2

    # 4. Conversation one-click export: wrong -> pending_fix with bad_sql & corrected_sql
    fix = qb.save_from_conversation(
        question="Count completed transactions",
        is_correct=False,
        generated_sql="SELECT COUNT(*) FROM fct_transactions WHERE status = 'COMPLEET'",
        corrected_sql="SELECT COUNT(*) AS cnt FROM fct_transactions WHERE status = 'completed'",
        business_stage="跨州履约",
        error_notes="Wrong enum casing",
    )
    assert fix["status"] == "pending_fix"
    assert "COMPLEET" in fix["bad_sql"]
    assert fix["snapshot"]["rows"][0]["cnt"] == 4

    # 5. Delete
    assert qb.delete_question(q1["id"]) is True
    assert qb.get_question(q1["id"]) is None
