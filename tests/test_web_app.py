"""Streamlit AppTest verification across Cockpit, Navigation, Chat/Attribution, Governance, and Metrics."""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest

from mcp_server.config import load_config
from mcp_server.metrics_store import MetricsStore
from mcp_server.profiler import profile_duckdb

APP_PATH = str(Path(__file__).resolve().parent.parent / "web" / "app.py")


def test_cockpit_default_home_and_jump_to_chat(monkeypatch) -> None:
    for key in ("COMMAND_CODE_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY"):
        monkeypatch.setenv(key, "")

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    assert not at.exception
    # Default home is Cockpit with 6 North-Star KPI cards
    assert len(at.metric) >= 6

    # Clicking "⚡ 一键归因" on delivered_gmv jumps to Chat & runs attribution
    at.button(key="cockpit_attr_delivered_gmv").click().run()
    assert not at.exception
    assert at.session_state["last_quick_attribution"] is not None
    assert at.session_state["last_quick_attribution"]["status"] == "ok"


def test_chat_view_offline_question_flow(monkeypatch) -> None:
    for key in ("COMMAND_CODE_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY"):
        monkeypatch.setenv(key, "")

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    assert not at.exception

    # Jump to chat via "💬 追问 AI"
    at.button(key="cockpit_ask_seller_high_risk_rate").click().run()
    assert not at.exception
    history = at.session_state["chat_history"]
    assert len(history) == 1
    assert history[0]["status"] == "ok"
    assert history[0]["row_count"] > 0


def test_profiler_no_double_total_prefix_and_metrics_tier_filter() -> None:
    cfg = load_config()
    store = MetricsStore(cfg)
    certified = store.list_metrics(tier="certified")
    assert len(certified) >= 14
    assert all(m.get("tier") == "certified" for m in certified)
    assert all(not m["name"].startswith("total_total_") for m in certified)

    prof = profile_duckdb(str(cfg.resolve_path(cfg.duckdb_path) or cfg.duckdb_path), schemas=["marts"])
    drafts = prof["draft_semantic_dict"]["metrics"]
    assert len(drafts) > 0
    assert all(not m["name"].startswith("total_total_") for m in drafts)
    assert all(m.get("tier") == "draft" for m in drafts)
