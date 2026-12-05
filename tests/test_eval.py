"""Tests for the 50 seed questions and the automated result-comparison evaluation engine."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from mcp_server.config import WarehouseConfig
from mcp_server.retry_engine import execute_with_retry
from scripts.run_eval import (
    DEFAULT_DB_PATH,
    DEFAULT_SEED_PATH,
    compare_results,
    compute_table_recall,
    load_questions,
    run_evaluation,
    run_three_round_comparison,
)


def test_seed_questions_distribution_and_schema() -> None:
    questions = load_questions(DEFAULT_SEED_PATH)
    assert len(questions) == 50

    bp_counts = Counter(q["business_process"] for q in questions)
    qt_counts = Counter(q["question_type"] for q in questions)

    expected_bps = {"招商转化", "分期支付", "跨州履约", "售后评价", "商户授信预警"}
    expected_qts = {"口径反问", "防膨胀连表", "同环比时间计算", "异动归因", "血缘排查"}

    assert set(bp_counts.keys()) == expected_bps
    assert set(qt_counts.keys()) == expected_qts
    assert all(c == 10 for c in bp_counts.values())
    assert all(c == 10 for c in qt_counts.values())


@pytest.mark.parametrize("q", load_questions(DEFAULT_SEED_PATH), ids=lambda q: q["id"])
def test_seed_question_executes_and_matches_snapshot(q: dict) -> None:
    cfg = WarehouseConfig(duckdb_path=str(DEFAULT_DB_PATH))
    res = execute_with_retry(
        sql=q["expected_sql"],
        config=cfg,
        regenerate_fn=None,
        treat_empty_as_anomaly=True,
        max_retries=0,
    )
    assert res["success"] is True, f"{q['id']} failed: {res.get('error')}"
    actual_rows = res["rows"]
    assert len(actual_rows) > 0, f"{q['id']} returned empty rows"

    expected_rows = q["expected_result"]["rows"]
    cmp_res = compare_results(expected_rows, actual_rows, float_tol=1e-4)
    assert cmp_res.matched is True, f"{q['id']} snapshot mismatch: {cmp_res.reason} {cmp_res.details}"


def test_compare_results_ignores_column_order() -> None:
    expected = [
        {"state": "SP", "orders": 100, "gmv": 1234.56},
        {"state": "RJ", "orders": 50, "gmv": 789.01},
    ]
    actual_reordered = [
        {"gmv": 789.01, "orders": 50, "state": "RJ"},
        {"gmv": 1234.56, "orders": 100, "state": "SP"},
    ]
    res = compare_results(expected, actual_reordered)
    assert res.matched is True


def test_compare_results_float_tolerance() -> None:
    expected = [{"metric": 0.123456, "amount": 1000.0}]
    within_tol = [{"metric": 0.123490, "amount": 1000.00005}]
    outside_tol = [{"metric": 0.125000, "amount": 1000.0}]

    assert compare_results(expected, within_tol, float_tol=1e-4).matched is True
    fail_res = compare_results(expected, outside_tol, float_tol=1e-4)
    assert fail_res.matched is False
    assert fail_res.reason == "value_mismatch"


def test_compare_results_row_count_mismatch_fails() -> None:
    expected = [{"a": 1}, {"a": 2}]
    actual_fewer = [{"a": 1}]
    actual_more = [{"a": 1}, {"a": 2}, {"a": 3}]

    res1 = compare_results(expected, actual_fewer)
    assert res1.matched is False
    assert res1.reason == "row_count_mismatch"

    res2 = compare_results(expected, actual_more)
    assert res2.matched is False
    assert res2.reason == "row_count_mismatch"


def test_compare_results_bool_vs_int_not_confused() -> None:
    expected = [{"flag": True}]
    actual = [{"flag": 1}]
    res = compare_results(expected, actual)
    assert res.matched is False


def test_table_recall_calculation() -> None:
    recall = compute_table_recall(
        ["marts.fct_orders", "marts.dim_sellers"],
        "SELECT COUNT(*) FROM marts.fct_orders f JOIN marts.dim_sellers s ON f.primary_seller_id = s.seller_id",
    )
    assert recall == 1.0

    partial = compute_table_recall(
        ["marts.fct_orders", "marts.dim_sellers"],
        "SELECT COUNT(*) FROM marts.fct_orders",
    )
    assert partial == 0.5


def test_run_evaluation_baseline_and_self_healing(tmp_path: Path) -> None:
    # 1. Baseline on first 5 questions writes reports cleanly
    summary = run_evaluation(
        questions_path=DEFAULT_SEED_PATH,
        db_path=DEFAULT_DB_PATH,
        reports_dir=tmp_path,
        limit=5,
        write_report=True,
    )
    assert summary["total_questions"] == 5
    assert summary["table_recall"] == 1.0
    assert summary["safety_guardrail_hit_rate"] == 1.0
    assert summary["first_pass_success_rate"] == 1.0
    assert summary["final_consistency_rate"] == 1.0
    assert (tmp_path / "latest_report.json").exists()
    assert (tmp_path / "latest_report.md").exists()

    # 2. Self-healing: attempt 1 fails with bad column, regenerate_fn fixes it
    def broken_predictor(q: dict) -> dict:
        return {
            "sql": "SELECT nonexistent_column FROM marts.fct_orders LIMIT 1",
            "retrieved_tables": q["expected_tables"],
            "regenerate_fn": lambda bad_sql, attempt, diag: q["expected_sql"],
        }

    healed_summary = run_evaluation(
        questions_path=DEFAULT_SEED_PATH,
        db_path=DEFAULT_DB_PATH,
        reports_dir=tmp_path,
        limit=3,
        predictor_fn=broken_predictor,
        write_report=False,
    )
    assert healed_summary["first_pass_success_rate"] == 0.0
    assert healed_summary["final_consistency_rate"] == 1.0


def test_three_round_comparison_and_zero_regression(tmp_path: Path) -> None:
    comp = run_three_round_comparison(
        questions_path=DEFAULT_SEED_PATH,
        db_path=DEFAULT_DB_PATH,
        reports_dir=tmp_path,
        mode="deterministic_harness_check",
        write_report=True,
    )
    assert comp["mode"] == "deterministic_harness_check"
    assert comp["live_llm_evaluated"] is False
    assert comp["zero_regression"] is True
    assert comp["regressions_r2_to_r3"] == []
    assert len(comp["rounds"]) == 3

    r1, r2, r3 = comp["rounds"]
    assert r1["safety_guardrail_hit_rate"] == 0.0
    assert r2["safety_guardrail_hit_rate"] == 1.0
    assert r3["safety_guardrail_hit_rate"] == 1.0
    assert r1["final_consistency_rate"] <= r2["final_consistency_rate"] <= r3["final_consistency_rate"]
    assert r3["final_consistency_rate"] == 1.0
    assert (tmp_path / "three_round_comparison.json").exists()
    assert (tmp_path / "three_round_comparison.md").exists()


def test_three_round_detects_regression_when_r3_breaks_r2_pass(tmp_path: Path) -> None:
    def always_pass(q: dict) -> dict:
        return {"sql": q["expected_sql"], "retrieved_tables": q["expected_tables"]}

    def regress_on_q01(q: dict) -> dict:
        if q["id"] == "Q01":
            return {"sql": "SELECT 0 AS wrong", "retrieved_tables": []}
        return {"sql": q["expected_sql"], "retrieved_tables": q["expected_tables"]}

    comp = run_three_round_comparison(
        questions_path=DEFAULT_SEED_PATH,
        db_path=DEFAULT_DB_PATH,
        reports_dir=tmp_path,
        limit=3,
        mode="deterministic_harness_check",
        round1_predictor=always_pass,
        round2_predictor=always_pass,
        round3_predictor=regress_on_q01,
        write_report=False,
    )
    assert comp["zero_regression"] is False
    assert comp["regressions_r2_to_r3"] == ["Q01"]
