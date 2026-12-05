"""Streamlit AppTest verification across all 4 views and offline demo flow."""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest

APP_PATH = str(Path(__file__).resolve().parent.parent / "web" / "app.py")


def test_all_four_views_render_without_exception() -> None:
    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    assert not at.exception

    for label in [
        "2. 血缘与质量巡检",
        "3. 指标探测与进化",
        "4. 活体评测与题库",
        "1. 智能问数与归因",
    ]:
        at.radio(key="nav_view").set_value(label).run()
        assert not at.exception, f"Exception in view '{label}': {at.exception}"


def test_view1_offline_self_healing_demo_flow(monkeypatch) -> None:
    for key in ("COMMAND_CODE_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY"):
        monkeypatch.setenv(key, "")
    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    assert not at.exception

    # Click the self-healing sample button (sample_q_3)
    at.button(key="sample_q_3").click().run()
    assert not at.exception
    history = at.session_state["chat_history"]
    assert len(history) == 1
    turn = history[0]
    assert turn["status"] == "ok"
    assert turn["attempts_used"] == 2
    assert turn["row_count"] > 0
