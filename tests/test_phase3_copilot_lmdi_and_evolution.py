"""Unit & integration tests for Phase 3: LMDI-I, Adtributor ranking, evolution feedback & slide-over copilot."""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest

from agent.attribution import (
    _enrich_adtributor_scores,
    compute_lmdi_decomposition,
    run_attribution,
)
from mcp_server.config import load_config
from mcp_server.evolution_store import EvolutionStore
from web.data_access import get_available_periods

APP_PATH = str(Path(__file__).resolve().parent.parent / "web" / "app.py")


def test_lmdi_decomposition_exact_zero_residual() -> None:
    # Y0 = 1000 * 150 = 150,000; Y1 = 1200 * 165 = 198,000; delta = +48,000
    lmdi = compute_lmdi_decomposition(
        "GMV = Orders × AOV",
        [
            ("orders", "订单量", 1000.0, 1200.0),
            ("aov", "客单价", 150.0, 165.0),
        ],
    )
    assert lmdi is not None
    assert lmdi["method"] == "LMDI-I"
    assert lmdi["evidence_level"] == "arithmetic_identity"
    assert lmdi["is_exact"] is True
    assert lmdi["residual"] < 1e-9
    contrib_sum = sum(f["contribution"] for f in lmdi["factors"])
    assert abs(contrib_sum - 48000.0) < 1e-6


def test_adtributor_surfaces_small_region_severe_deterioration() -> None:
    # Giant region SP has tiny rate shift (0.05 -> 0.052) with huge volume share (0.80),
    # Small region AL has severe rate deterioration (0.05 -> 0.35) with small volume share (0.05).
    slices = [
        {
            "value": "SP",
            "baseline_ratio": 0.05,
            "target_ratio": 0.052,
            "baseline_share": 0.80,
            "target_share": 0.80,
            "total_effect": 0.0016,
        },
        {
            "value": "AL",
            "baseline_ratio": 0.05,
            "target_ratio": 0.35,
            "baseline_share": 0.05,
            "target_share": 0.05,
            "total_effect": 0.015,
        },
        {
            "value": "RJ",
            "baseline_ratio": 0.06,
            "target_ratio": 0.061,
            "baseline_share": 0.15,
            "target_share": 0.15,
            "total_effect": 0.00015,
        },
    ]
    ranked = _enrich_adtributor_scores(slices, is_ratio=True, scale=1.0)
    assert ranked[0]["value"] == "AL"
    assert ranked[0]["surprise_score"] > ranked[1]["surprise_score"]
    assert 0.0 <= ranked[0]["adtributor_score"] <= 1.0


def test_real_warehouse_lmdi_and_adtributor_attribution() -> None:
    cfg = load_config()
    db_path = str(cfg.resolve_path(cfg.duckdb_path) or cfg.duckdb_path)
    pinfo = get_available_periods(db_path)
    t_period = pinfo["default_target"]
    b_period = pinfo["default_base"]

    # Additive multiplicative identity metric: delivered_gmv = delivered_orders_count * avg_order_value
    res_gmv = run_attribution(cfg, "delivered_gmv", b_period, t_period, top_k=5)
    assert res_gmv["status"] == "ok"
    assert "identity_decomposition" in res_gmv
    lmdi = res_gmv["identity_decomposition"]
    assert lmdi["is_exact"] is True
    assert lmdi["residual"] < 1e-6
    assert len(lmdi["factors"]) == 2
    assert "adtributor_drivers" in res_gmv
    assert "evidence_tiers" in res_gmv

    # Ratio metric: delivery_late_rate
    res_ratio = run_attribution(cfg, "delivery_late_rate", b_period, t_period, top_k=5)
    assert res_ratio["status"] == "ok"
    assert "adtributor_drivers" in res_ratio
    first_dim = next(iter(res_ratio["adtributor_drivers"].keys()))
    first_slice = res_ratio["adtributor_drivers"][first_dim][0]
    assert {"explanatory_power", "surprise_score", "adtributor_score"}.issubset(set(first_slice.keys()))


def test_evolution_feedback_to_metric_starter_questions(tmp_path: Path) -> None:
    cfg = load_config()
    evo = EvolutionStore(store_path=tmp_path / "evo_test.json", config=cfg)
    evo.promote_few_shot(
        "上个月高风险授信商户集中在哪些州和行业？",
        "SELECT seller_state, COUNT(*) AS cnt FROM marts.mart_seller_credit_health WHERE credit_risk_tier = 'high_risk' GROUP BY 1",
        score=0.96,
        tags=["seller_high_risk_rate", "商户授信风控"],
        config=cfg,
    )

    prompts = evo.get_metric_starter_questions(
        "seller_high_risk_rate",
        base_table="marts.mart_seller_credit_health",
        display_name="高风险授信商户占比",
        static_questions=["默认静态问题A", "默认静态问题B"],
        limit=3,
    )
    assert len(prompts) == 3
    assert prompts[0]["source"] == "evolution"
    assert "高风险授信商户" in prompts[0]["question"]
    assert prompts[1]["source"] == "certified_default"


def test_app_phase3_copilot_drawer_and_two_tier_attribution(monkeypatch) -> None:
    for key in ("COMMAND_CODE_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY"):
        monkeypatch.setenv(key, "")

    # 1. Verify persistent right Copilot pane executes inline diagnosis directly from Cockpit without switching page
    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    assert not at.exception
    assert at.session_state["shell_copilot_open"] is True

    at.button(key="cockpit_alert_agent_btn").click().run()
    assert not at.exception
    assert at.session_state["active_view"] == "cockpit"
    assert len(at.session_state["cockpit_copilot_messages"]) >= 1

    # 2. Verify two-tier attribution (LMDI + Adtributor) renders cleanly on Chat page
    at2 = AppTest.from_file(APP_PATH, default_timeout=25)
    at2.run()
    at2.button(key="cockpit_attr_delivered_gmv").click().run()
    assert not at2.exception
    attr_res = at2.session_state["last_quick_attribution"]
    assert attr_res is not None
    assert attr_res["status"] == "ok"
    assert "identity_decomposition" in attr_res
    assert "adtributor_drivers" in attr_res
