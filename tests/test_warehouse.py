"""0105: End-to-end verification tests for the Olist DuckDB data warehouse, lineage, and quality report."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import duckdb
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WAREHOUSE_PATH = PROJECT_ROOT / "data" / "warehouse" / "olist_dw.duckdb"
LINEAGE_PATH = PROJECT_ROOT / "data" / "warehouse" / "lineage.json"
QUALITY_PATH = PROJECT_ROOT / "data" / "warehouse" / "quality_report.json"

EXPECTED_RAW_COUNTS = {
    "raw_orders": 99441,
    "raw_order_items": 112650,
    "raw_order_payments": 103886,
    "raw_order_reviews": 99224,
    "raw_customers": 99441,
    "raw_products": 32951,
    "raw_sellers": 3095,
    "raw_geolocation": 1000163,
    "raw_category_translation": 73,
    "raw_marketing_qualified_leads": 8000,
    "raw_closed_deals": 842,
}


@pytest.fixture(scope="module")
def con():
    assert WAREHOUSE_PATH.exists(), f"Missing warehouse: {WAREHOUSE_PATH}"
    conn = duckdb.connect(str(WAREHOUSE_PATH), read_only=True)
    yield conn
    conn.close()


def test_raw_table_row_counts(con: duckdb.DuckDBPyConnection) -> None:
    for table, expected in EXPECTED_RAW_COUNTS.items():
        actual = con.execute(f"SELECT COUNT(*) FROM raw.{table}").fetchone()[0]
        assert actual == expected, f"raw.{table}: expected {expected}, got {actual}"


def test_date_shift_and_timestamp_cleaning(con: duckdb.DuckDBPyConnection) -> None:
    min_dt, max_dt = con.execute(
        "SELECT MIN(order_purchase_date), MAX(order_purchase_date) FROM marts.fct_orders"
    ).fetchone()
    assert max_dt == dt.date(2026, 11, 30)
    assert min_dt >= dt.date(2024, 1, 1)

    inversions = con.execute(
        """
        SELECT COUNT(*) FROM marts.fct_orders
        WHERE (order_approved_at IS NOT NULL AND order_approved_at < order_purchase_timestamp)
           OR (order_delivered_carrier_date IS NOT NULL AND order_delivered_carrier_date < order_purchase_timestamp)
           OR (order_delivered_carrier_date IS NOT NULL AND order_approved_at IS NOT NULL AND order_delivered_carrier_date < order_approved_at)
           OR (order_delivered_customer_date IS NOT NULL AND order_delivered_carrier_date IS NOT NULL AND order_delivered_customer_date < order_delivered_carrier_date)
        """
    ).fetchone()[0]
    assert inversions == 0


def test_repeat_purchase_rate_around_three_percent(con: duckdb.DuckDBPyConnection) -> None:
    total_cust, repeat_cust, rate = con.execute(
        """
        SELECT
            COUNT(*),
            SUM(CASE WHEN is_repeat_customer THEN 1 ELSE 0 END),
            SUM(CASE WHEN is_repeat_customer THEN 1.0 ELSE 0.0 END) / COUNT(*)
        FROM marts.dim_customers
        """
    ).fetchone()
    assert total_cust == 96096
    assert repeat_cust > 2500
    assert 0.025 <= rate <= 0.035, f"Expected ~3% repeat rate, got {rate:.4%}"


def test_payment_aggregation_anti_fanout(con: duckdb.DuckDBPyConnection) -> None:
    fct_rows = con.execute("SELECT COUNT(*) FROM marts.fct_orders").fetchone()[0]
    assert fct_rows == 99441

    raw_total = con.execute("SELECT SUM(payment_value) FROM raw.raw_order_payments").fetchone()[0]
    fct_total = con.execute("SELECT SUM(total_payment_value) FROM marts.fct_orders").fetchone()[0]
    rel_diff = abs(fct_total - raw_total) / raw_total
    assert rel_diff < 0.0001, f"Payment aggregation diff {rel_diff:.6%} >= 0.01%"


def test_marts_populated_and_funnel_linked(con: duckdb.DuckDBPyConnection) -> None:
    sellers_total, funnel_acquired = con.execute(
        "SELECT COUNT(*), SUM(CASE WHEN is_funnel_acquired THEN 1 ELSE 0 END) FROM marts.dim_sellers"
    ).fetchone()
    assert sellers_total == 3095
    assert funnel_acquired > 0

    kpi_rows = con.execute("SELECT COUNT(*) FROM marts.mart_monthly_business_kpis").fetchone()[0]
    assert kpi_rows > 1000

    credit_rows = con.execute("SELECT COUNT(*) FROM marts.mart_seller_credit_health").fetchone()[0]
    assert credit_rows > 5000
    tiers = {
        r[0]
        for r in con.execute("SELECT DISTINCT credit_risk_tier FROM marts.mart_seller_credit_health").fetchall()
    }
    assert tiers.issubset({"low_risk", "medium_risk", "high_risk"})
    assert len(tiers) == 3


def test_lineage_and_quality_artifacts() -> None:
    assert LINEAGE_PATH.exists()
    assert QUALITY_PATH.exists()

    lineage = json.loads(LINEAGE_PATH.read_text(encoding="utf-8"))
    assert lineage["total_nodes"] >= 33
    assert lineage["total_edges"] >= 30
    assert "marts.fct_orders" in lineage["nodes"]
    assert "marts.mart_seller_credit_health" in lineage["nodes"]
    assert "staging.stg_orders" in lineage["nodes"]["marts.fct_orders"]["upstream"]

    quality = json.loads(QUALITY_PATH.read_text(encoding="utf-8"))
    assert quality["dbt_summary"]["all_passed"] is True
    assert quality["dbt_summary"]["total_models"] == 22
    assert quality["dbt_summary"]["passed_tests"] == quality["dbt_summary"]["total_tests"]
    assert quality["integrity_checks"]["payment_relative_diff"] < 0.0001
