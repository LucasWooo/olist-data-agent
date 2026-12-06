"""Integration tests for the 70/30 Dual-Pane Cockpit + Persistent AI Copilot redesign."""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest

from mcp_server.config import load_config
from web.copilot_prompts import OLIST_PROMPT_CATEGORIES, build_executive_markdown_report
from web.data_access import (
    get_delay_vs_score_curve,
    get_dual_pane_kpi_summary,
    get_late_orders_sample,
    get_payment_and_installment_stats,
    get_state_geo_overview,
)

APP_PATH = str(Path(__file__).resolve().parent.parent / "web" / "app.py")


def test_real_duckdb_dual_pane_queries() -> None:
    cfg = load_config()
    db_path = str(cfg.resolve_path(cfg.duckdb_path) or cfg.duckdb_path)

    geo_df = get_state_geo_overview(db_path, "all", None)
    assert not geo_df.empty
    assert "SP" in geo_df["state_code"].tolist()
    assert "RJ" in geo_df["state_code"].tolist()

    kpi_all = get_dual_pane_kpi_summary(db_path, "all", None, "ALL")
    kpi_rj = get_dual_pane_kpi_summary(db_path, "all", None, "RJ")
    assert kpi_all["delivered_gmv"] > kpi_rj["delivered_gmv"] > 0
    assert 0 < kpi_all["on_time_rate_pct"] <= 100
    assert 1 <= kpi_all["avg_review_score"] <= 5
    assert 2.0 <= kpi_all["repeat_rate_pct"] <= 5.0

    delay_df = get_delay_vs_score_curve(db_path, "all", None, "ALL")
    assert len(delay_df) >= 5
    ontime_score = float(delay_df.iloc[0]["avg_score"])
    severe_late_score = float(delay_df.iloc[-1]["avg_score"])
    assert ontime_score > severe_late_score + 1.5

    pay = get_payment_and_installment_stats(db_path, "all", None, "ALL")
    assert not pay["share"].empty
    assert not pay["installments"].empty

    late_df = get_late_orders_sample(db_path, "all", None, "RJ", limit=10)
    assert not late_df.empty

    md = build_executive_markdown_report(
        scope_label="RJ · 里约热内卢",
        period_label="全周期汇总",
        kpi=kpi_rj,
        top_risk_state=geo_df[geo_df["state_code"] == "RJ"].iloc[0].to_dict(),
    )
    assert "Olist 巴西大区月度经营与履约诊断简报" in md
    assert sum(len(v) for v in OLIST_PROMPT_CATEGORIES.values()) == 12


def test_app_dual_pane_state_sync_copilot_and_pin_to_canvas(monkeypatch) -> None:
    for key in ("COMMAND_CODE_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY"):
        monkeypatch.setenv(key, "")

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    assert not at.exception

    # 1. Trigger executive alert diagnose button -> syncs state filter & executes Copilot inline query
    at.button(key="cockpit_alert_agent_btn").click().run()
    assert not at.exception
    assert at.session_state["cockpit_state_filter"] != "ALL"

    msgs = at.session_state["cockpit_copilot_messages"]
    assert len(msgs) >= 1
    assert msgs[0]["status"] == "ok"
    assert len(msgs[0].get("rows") or []) > 0

    # 2. Pin the generated chart from Right Copilot -> Left Canvas Dynamic Extension Slot
    pin_btns = [b for b in at.button if b.key and b.key.startswith("copilot_pin_")]
    assert len(pin_btns) >= 1
    pin_btns[0].click().run()
    assert not at.exception
    assert len(at.session_state["pinned_dashboard_charts"]) == 1

    # 4. Toggle right copilot pane collapse/expand cleanly via Unified Shell header button
    assert at.session_state["shell_copilot_open"] is True
    at.button(key="cockpit_toggle_copilot_btn").click().run()
    assert not at.exception
    assert at.session_state["shell_copilot_open"] is False
    at.button(key="cockpit_toggle_copilot_btn").click().run()
    assert not at.exception
    assert at.session_state["shell_copilot_open"] is True

    # 5. Open Power BI Decomposition Tree dialog & trigger AI auto-trace primary path
    assert at.session_state["active_view"] == "cockpit"
    at.button(key="cockpit_open_decomp_tree_btn").click().run()
    assert not at.exception
    at.button(key="pbi_ai_trace_btn_dialog").click().run()
    assert not at.exception
    assert at.session_state["pbi_ai_trace_active"] is True
    assert at.session_state["pbi_expanded_l1"] is not None
