"""Unit & integration tests for Phase 2: sqlglot AST drilldown, trust badges, anomaly radar & metric tree."""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest

from mcp_server.config import load_config
from mcp_server.drilldown import (
    extract_sql_trust_summary,
    get_legal_drilldown_dimensions,
    rewrite_sql_for_drilldown,
)
from mcp_server.metrics_store import MetricsStore
from web.data_access import (
    build_metric_tree_by_domain,
    get_anomaly_radar,
    get_available_periods,
    get_certified_metrics_snapshot,
    query_df,
)

APP_PATH = str(Path(__file__).resolve().parent.parent / "web" / "app.py")


def test_trust_summary_simple_and_complex_fallback() -> None:
    cfg = load_config()
    simple_sql = (
        "SELECT SUM(delivered_gmv) AS gmv "
        "FROM marts.fct_orders "
        "WHERE is_delivered = TRUE"
    )
    summary = extract_sql_trust_summary(simple_sql, config=cfg)
    assert summary["guardrail_passed"] is True
    assert "marts.fct_orders" in summary["tables"]
    assert "SUM" in summary["aggregations"]
    assert len(summary["filters"]) == 1
    assert summary["can_ast_drilldown"] is True

    # Complex CTE query should automatically signal fallback to LLM
    cte_sql = (
        "WITH base AS (SELECT customer_state, delivered_gmv FROM marts.fct_orders) "
        "SELECT customer_state, SUM(delivered_gmv) AS gmv FROM base GROUP BY 1"
    )
    cte_summary = extract_sql_trust_summary(cte_sql, config=cfg)
    assert cte_summary["guardrail_passed"] is True
    assert cte_summary["can_ast_drilldown"] is False
    assert cte_summary["fallback_reason"] is not None

    # Window function query should also fall back to LLM
    win_sql = (
        "SELECT customer_state, SUM(delivered_gmv) AS gmv, "
        "RANK() OVER (ORDER BY SUM(delivered_gmv) DESC) AS rk "
        "FROM marts.fct_orders GROUP BY 1"
    )
    win_summary = extract_sql_trust_summary(win_sql, config=cfg)
    assert win_summary["can_ast_drilldown"] is False


def test_ast_drilldown_rewrite_and_real_duckdb_execution() -> None:
    cfg = load_config()
    db_path = str(cfg.resolve_path(cfg.duckdb_path) or cfg.duckdb_path)
    store = MetricsStore(cfg)
    certified = store.list_metrics(tier="certified")

    base_sql = (
        "SELECT SUM(delivered_gmv) AS gmv, COUNT(*) AS orders_cnt "
        "FROM marts.fct_orders "
        "WHERE is_delivered = TRUE"
    )
    legal_dims = get_legal_drilldown_dimensions(base_sql, certified, config=cfg)
    dim_cols = [d["column"] for d in legal_dims]
    assert "customer_state" in dim_cols
    assert "primary_payment_type" in dim_cols

    res = rewrite_sql_for_drilldown(
        base_sql,
        "customer_state",
        config=cfg,
        limit=10,
        allowed_dimensions=set(dim_cols),
    )
    assert res["status"] == "ok"
    assert "customer_state" in res["rewritten_sql"].lower()
    assert "group by" in res["rewritten_sql"].lower()

    df = query_df(db_path, res["rewritten_sql"])
    assert not df.empty
    assert len(df) <= 10
    assert "customer_state" in df.columns

    # Reject non-whitelisted or malformed column
    bad_res = rewrite_sql_for_drilldown(base_sql, "customer_state; DROP TABLE x", config=cfg)
    assert bad_res["status"] == "error"

    unlisted_res = rewrite_sql_for_drilldown(
        base_sql,
        "order_id",
        config=cfg,
        allowed_dimensions=set(dim_cols),
    )
    assert unlisted_res["status"] == "error"

    # Complex UNION falls back to LLM cleanly
    union_sql = (
        "SELECT customer_state, SUM(delivered_gmv) AS gmv FROM marts.fct_orders GROUP BY 1 "
        "UNION ALL "
        "SELECT customer_state, SUM(delivered_gmv) AS gmv FROM marts.fct_orders GROUP BY 1"
    )
    fb = rewrite_sql_for_drilldown(union_sql, "primary_payment_type", config=cfg)
    assert fb["status"] == "fallback_to_llm"


def test_anomaly_radar_and_three_level_metric_tree() -> None:
    cfg = load_config()
    db_path = str(cfg.resolve_path(cfg.duckdb_path) or cfg.duckdb_path)
    sem_path = str(cfg.resolve_path(cfg.semantic_dict_path) or cfg.semantic_dict_path)

    periods_info = get_available_periods(db_path)
    t_period = periods_info["default_target"]
    b_period = periods_info["default_base"]
    assert t_period and b_period

    snapshots = get_certified_metrics_snapshot(db_path, sem_path, t_period, b_period)
    assert len(snapshots) >= 14
    assert snapshots["delivered_gmv"]["current_value"] is not None
    assert snapshots["seller_high_risk_rate"]["current_value"] is not None

    alerts = get_anomaly_radar(db_path, sem_path, t_period, b_period)
    assert isinstance(alerts, list)
    # Critical deteriorations must be ranked before positive spikes
    if len(alerts) >= 2:
        ranks = [0 if a["is_deterioration"] else 1 for a in alerts]
        assert ranks == sorted(ranks)

    tree = build_metric_tree_by_domain(snapshots)
    assert {"交易营收", "履约供应链", "商户授信风控"}.issubset(set(tree.keys()))
    # Verify identity vs driver edges exist under 交易营收 -> delivered_gmv
    rev_roots = {r["name"]: r for r in tree["交易营收"]}
    assert "delivered_gmv" in rev_roots
    child_edges = {c["name"]: c["edge_type"] for c in rev_roots["delivered_gmv"]["children"]}
    assert child_edges.get("delivered_orders_count") == "identity"
    assert child_edges.get("avg_order_value") == "identity"


def test_app_phase2_lineage_jump_and_ast_drilldown_flow(monkeypatch) -> None:
    for key in ("COMMAND_CODE_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY"):
        monkeypatch.setenv(key, "")

    # 1. Verify Cockpit renders clean pyramid cards & jump to Chat/Governance works
    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    assert not at.exception
    assert len(at.metric) >= 6

    # Jump to Chat via "💬 追问高风险商户", then jump to Governance via trust-badge lineage button
    at.button(key="cockpit_ask_seller_high_risk_rate").click().run()
    assert not at.exception
    at.button(key="chat_lin_turn_0").click().run()
    assert not at.exception
    assert at.session_state["active_view"] == "governance"
    assert at.session_state["lin_target"] is not None

    # 2. Verify Chat page trust badges + zero-hallucination AST drilldown capsule
    at2 = AppTest.from_file(APP_PATH, default_timeout=25)
    at2.run()
    assert not at2.exception
    at2.button(key="cockpit_ask_seller_high_risk_rate").click().run()
    assert not at2.exception

    history = at2.session_state["chat_history"]
    assert len(history) == 1
    assert history[0]["status"] == "ok"

    # Find any rendered AST drill-down button for turn 0 and click it
    drill_buttons = [b for b in at2.button if b.key and b.key.startswith("ast_drill_0_")]
    assert len(drill_buttons) >= 1
    drill_buttons[0].click().run()
    assert not at2.exception

    drill_res = at2.session_state["chat_history"][0].get("ast_drilldown_result")
    assert drill_res is not None
    assert drill_res.get("error") is None
    assert drill_res.get("row_count", 0) > 0
    assert "group by" in drill_res.get("sql", "").lower()
