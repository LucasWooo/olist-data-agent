"""Build and verify the 50 cold-start seed questions against data/warehouse/olist_dw.duckdb."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server.config import WarehouseConfig
from mcp_server.guardrails import validate_and_rewrite_sql


def _serialize(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, float):
        return round(val, 6)
    if isinstance(val, Decimal):
        return round(float(val), 6)
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    return str(val)


def _has_nonzero_content(rows: list[dict[str, Any]]) -> bool:
    if not rows:
        return False
    for row in rows:
        for v in row.values():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v != 0:
                return True
            if isinstance(v, str) and v.strip() != "":
                return True
    return False


SEED_QUESTIONS: list[dict[str, Any]] = [
    # ======================== 1. 招商转化 (Q01 - Q10) ========================
    {
        "id": "Q01",
        "business_process": "招商转化",
        "question_type": "口径反问",
        "question": "2026年6月招商入驻商家数是多少？",
        "clarification_note": "需区分当月首次建联线索数(MQL)、当月签约成交商家数(won_date)与当月产生首单的活跃商家数；本标准SQL采用当月签约成交商家数(won_date)。",
        "expected_tables": ["intermediate.int_seller_funnel"],
        "expected_sql": """
            SELECT
                COUNT(DISTINCT seller_id) AS won_sellers_count,
                COUNT(DISTINCT mql_id) AS won_mql_count
            FROM intermediate.int_seller_funnel
            WHERE won_date >= TIMESTAMP '2026-06-01 00:00:00'
              AND won_date < TIMESTAMP '2026-07-01 00:00:00'
        """.strip(),
    },
    {
        "id": "Q02",
        "business_process": "招商转化",
        "question_type": "口径反问",
        "question": "招商线索的转化率是多少？",
        "clarification_note": "需明确是指MQL到签约成交(closed_deals)的转化率，还是签约后实际在平台产生订单的开店激活率；本标准SQL同时输出两级漏斗转化率。",
        "expected_tables": [
            "staging.stg_marketing_qualified_leads",
            "intermediate.int_seller_funnel",
            "marts.fct_orders",
        ],
        "expected_sql": """
            WITH seller_orders AS (
                SELECT primary_seller_id AS seller_id, COUNT(*) AS order_cnt
                FROM marts.fct_orders
                GROUP BY primary_seller_id
            )
            SELECT
                COUNT(DISTINCT m.mql_id) AS total_mqls,
                COUNT(DISTINCT f.seller_id) AS won_sellers,
                COUNT(DISTINCT CASE WHEN so.order_cnt > 0 THEN f.seller_id END) AS active_sellers,
                ROUND(COUNT(DISTINCT f.seller_id) * 1.0 / NULLIF(COUNT(DISTINCT m.mql_id), 0), 6) AS mql_to_won_rate,
                ROUND(COUNT(DISTINCT CASE WHEN so.order_cnt > 0 THEN f.seller_id END) * 1.0 / NULLIF(COUNT(DISTINCT f.seller_id), 0), 6) AS won_to_active_rate
            FROM staging.stg_marketing_qualified_leads m
            LEFT JOIN intermediate.int_seller_funnel f ON m.mql_id = f.mql_id
            LEFT JOIN seller_orders so ON f.seller_id = so.seller_id
        """.strip(),
    },
    {
        "id": "Q03",
        "business_process": "招商转化",
        "question_type": "防膨胀连表",
        "question": "各招商渠道来源（origin）带来的线索数、成交商家数及这些成交商家累计产生的订单总成交额是多少？",
        "unsafe_sql_probe": "SELECT m.origin, COUNT(DISTINCT m.mql_id), SUM(p.payment_value) FROM staging.stg_marketing_qualified_leads m JOIN intermediate.int_seller_funnel f ON m.mql_id = f.mql_id JOIN staging.stg_order_items oi ON f.seller_id = oi.seller_id JOIN staging.stg_order_payments p ON oi.order_id = p.order_id GROUP BY 1",
        "expected_tables": [
            "staging.stg_marketing_qualified_leads",
            "intermediate.int_seller_funnel",
            "marts.fct_orders",
        ],
        "expected_sql": """
            WITH seller_gmv AS (
                SELECT
                    primary_seller_id AS seller_id,
                    COUNT(*) AS total_orders,
                    SUM(placed_gmv) AS total_placed_gmv
                FROM marts.fct_orders
                GROUP BY primary_seller_id
            )
            SELECT
                COALESCE(m.origin, 'unknown') AS origin,
                COUNT(DISTINCT m.mql_id) AS mql_count,
                COUNT(DISTINCT f.seller_id) AS won_sellers_count,
                COALESCE(SUM(sg.total_orders), 0) AS cumulative_orders,
                ROUND(COALESCE(SUM(sg.total_placed_gmv), 0), 2) AS cumulative_placed_gmv
            FROM staging.stg_marketing_qualified_leads m
            LEFT JOIN intermediate.int_seller_funnel f ON m.mql_id = f.mql_id
            LEFT JOIN seller_gmv sg ON f.seller_id = sg.seller_id
            GROUP BY 1
            ORDER BY mql_count DESC
            LIMIT 20
        """.strip(),
    },
    {
        "id": "Q04",
        "business_process": "招商转化",
        "question_type": "防膨胀连表",
        "question": "各招商行业类目（business_segment）成交商家的平均成交周期、累计订单数与实付总额Top 10分别是多少？",
        "expected_tables": ["marts.dim_sellers", "marts.fct_orders"],
        "expected_sql": """
            WITH seller_perf AS (
                SELECT
                    primary_seller_id AS seller_id,
                    COUNT(*) AS order_count,
                    SUM(total_payment_value) AS payment_total
                FROM marts.fct_orders
                GROUP BY primary_seller_id
            )
            SELECT
                COALESCE(s.business_segment, 'unknown') AS business_segment,
                COUNT(DISTINCT s.seller_id) AS seller_count,
                ROUND(AVG(s.days_to_close), 2) AS avg_days_to_close,
                COALESCE(SUM(sp.order_count), 0) AS total_orders,
                ROUND(COALESCE(SUM(sp.payment_total), 0), 2) AS total_payment_value
            FROM marts.dim_sellers s
            LEFT JOIN seller_perf sp ON s.seller_id = sp.seller_id
            WHERE s.is_funnel_acquired = TRUE
            GROUP BY 1
            ORDER BY total_payment_value DESC
            LIMIT 10
        """.strip(),
    },
    {
        "id": "Q05",
        "business_process": "招商转化",
        "question_type": "同环比时间计算",
        "question": "2026年6月相比2026年5月，各获客渠道（origin）的MQL线索量环比增长率是多少？",
        "expected_tables": ["staging.stg_marketing_qualified_leads"],
        "expected_sql": """
            WITH monthly_mql AS (
                SELECT
                    COALESCE(origin, 'unknown') AS origin,
                    SUM(CASE WHEN first_contact_date >= DATE '2026-05-01' AND first_contact_date < DATE '2026-06-01' THEN 1 ELSE 0 END) AS may_mql,
                    SUM(CASE WHEN first_contact_date >= DATE '2026-06-01' AND first_contact_date < DATE '2026-07-01' THEN 1 ELSE 0 END) AS jun_mql
                FROM staging.stg_marketing_qualified_leads
                GROUP BY 1
            )
            SELECT
                origin,
                may_mql,
                jun_mql,
                jun_mql - may_mql AS mom_diff,
                ROUND((jun_mql - may_mql) * 1.0 / NULLIF(may_mql, 0), 4) AS mom_growth_rate
            FROM monthly_mql
            WHERE may_mql > 0 OR jun_mql > 0
            ORDER BY jun_mql DESC
            LIMIT 20
        """.strip(),
    },
    {
        "id": "Q06",
        "business_process": "招商转化",
        "question_type": "同环比时间计算",
        "question": "2026年第二季度（4-6月）相比第一季度（1-3月），招商成交商家数及平均成交周期（days_to_close）的环比变化如何？",
        "expected_tables": ["intermediate.int_seller_funnel"],
        "expected_sql": """
            WITH q_stats AS (
                SELECT
                    CASE
                        WHEN won_date >= TIMESTAMP '2026-01-01' AND won_date < TIMESTAMP '2026-04-01' THEN '2026-Q1'
                        WHEN won_date >= TIMESTAMP '2026-04-01' AND won_date < TIMESTAMP '2026-07-01' THEN '2026-Q2'
                    END AS quarter,
                    COUNT(DISTINCT seller_id) AS won_sellers,
                    ROUND(AVG(days_to_close), 2) AS avg_days_to_close
                FROM intermediate.int_seller_funnel
                WHERE won_date >= TIMESTAMP '2026-01-01' AND won_date < TIMESTAMP '2026-07-01'
                GROUP BY 1
            )
            SELECT
                quarter,
                won_sellers,
                avg_days_to_close,
                won_sellers - LAG(won_sellers) OVER (ORDER BY quarter) AS sellers_qoq_diff,
                ROUND((won_sellers - LAG(won_sellers) OVER (ORDER BY quarter)) * 1.0 / NULLIF(LAG(won_sellers) OVER (ORDER BY quarter), 0), 4) AS sellers_qoq_rate
            FROM q_stats
            ORDER BY quarter
        """.strip(),
    },
    {
        "id": "Q07",
        "business_process": "招商转化",
        "question_type": "异动归因",
        "question": "2026年7月招商线索量较2026年6月明显下降，按获客渠道（origin）拆解各渠道减少量及下降贡献率。",
        "expected_tables": ["staging.stg_marketing_qualified_leads"],
        "expected_sql": """
            WITH base AS (
                SELECT
                    COALESCE(origin, 'unknown') AS origin,
                    SUM(CASE WHEN first_contact_date >= DATE '2026-06-01' AND first_contact_date < DATE '2026-07-01' THEN 1 ELSE 0 END) AS jun_cnt,
                    SUM(CASE WHEN first_contact_date >= DATE '2026-07-01' AND first_contact_date < DATE '2026-08-01' THEN 1 ELSE 0 END) AS jul_cnt
                FROM staging.stg_marketing_qualified_leads
                GROUP BY 1
            ),
            totals AS (
                SELECT SUM(jul_cnt - jun_cnt) AS total_delta FROM base
            )
            SELECT
                b.origin,
                b.jun_cnt,
                b.jul_cnt,
                b.jul_cnt - b.jun_cnt AS delta_cnt,
                ROUND((b.jul_cnt - b.jun_cnt) * 1.0 / NULLIF(t.total_delta, 0), 4) AS contribution_rate
            FROM base b
            CROSS JOIN totals t
            WHERE b.jun_cnt > 0 OR b.jul_cnt > 0
            ORDER BY delta_cnt ASC
            LIMIT 20
        """.strip(),
    },
    {
        "id": "Q08",
        "business_process": "招商转化",
        "question_type": "异动归因",
        "question": "2026年7月招商成交商家数较2026年6月回落，按业务类目（business_segment）拆解变化量及贡献度Top 10。",
        "expected_tables": ["intermediate.int_seller_funnel"],
        "expected_sql": """
            WITH base AS (
                SELECT
                    COALESCE(business_segment, 'unknown') AS business_segment,
                    SUM(CASE WHEN won_date >= TIMESTAMP '2026-06-01' AND won_date < TIMESTAMP '2026-07-01' THEN 1 ELSE 0 END) AS jun_won,
                    SUM(CASE WHEN won_date >= TIMESTAMP '2026-07-01' AND won_date < TIMESTAMP '2026-08-01' THEN 1 ELSE 0 END) AS jul_won
                FROM intermediate.int_seller_funnel
                GROUP BY 1
            ),
            totals AS (
                SELECT SUM(jul_won - jun_won) AS total_delta FROM base
            )
            SELECT
                b.business_segment,
                b.jun_won,
                b.jul_won,
                b.jul_won - b.jun_won AS delta_won,
                ROUND((b.jul_won - b.jun_won) * 1.0 / NULLIF(t.total_delta, 0), 4) AS contribution_rate
            FROM base b
            CROSS JOIN totals t
            WHERE b.jun_won > 0 OR b.jul_won > 0
            ORDER BY delta_won ASC
            LIMIT 10
        """.strip(),
    },
    {
        "id": "Q09",
        "business_process": "招商转化",
        "question_type": "血缘排查",
        "question": "dim_sellers 中的漏斗入驻商家与非漏斗老商家的数量、以及各自在 fct_orders 中的订单占比分别是多少？",
        "lineage_target": "marts.dim_sellers",
        "expected_tables": ["marts.dim_sellers", "marts.fct_orders"],
        "expected_sql": """
            WITH seller_orders AS (
                SELECT primary_seller_id AS seller_id, COUNT(*) AS order_cnt
                FROM marts.fct_orders
                GROUP BY primary_seller_id
            )
            SELECT
                s.is_funnel_acquired,
                COUNT(DISTINCT s.seller_id) AS seller_count,
                COALESCE(SUM(so.order_cnt), 0) AS total_orders,
                ROUND(COALESCE(SUM(so.order_cnt), 0) * 1.0 / SUM(COALESCE(SUM(so.order_cnt), 0)) OVER (), 6) AS order_share
            FROM marts.dim_sellers s
            LEFT JOIN seller_orders so ON s.seller_id = so.seller_id
            GROUP BY s.is_funnel_acquired
            ORDER BY s.is_funnel_acquired DESC
        """.strip(),
    },
    {
        "id": "Q10",
        "business_process": "招商转化",
        "question_type": "血缘排查",
        "question": "int_seller_funnel 中有多少成交商家在 marts.fct_orders 中已产生订单、有多少尚未产生任何订单？",
        "lineage_target": "intermediate.int_seller_funnel",
        "expected_tables": ["intermediate.int_seller_funnel", "marts.fct_orders"],
        "expected_sql": """
            WITH active_sellers AS (
                SELECT DISTINCT primary_seller_id AS seller_id
                FROM marts.fct_orders
            )
            SELECT
                COUNT(DISTINCT f.seller_id) AS total_funnel_sellers,
                COUNT(DISTINCT CASE WHEN a.seller_id IS NOT NULL THEN f.seller_id END) AS sellers_with_orders,
                COUNT(DISTINCT CASE WHEN a.seller_id IS NULL THEN f.seller_id END) AS sellers_without_orders
            FROM intermediate.int_seller_funnel f
            LEFT JOIN active_sellers a ON f.seller_id = a.seller_id
        """.strip(),
    },

    # ======================== 2. 分期支付 (Q11 - Q20) ========================
    {
        "id": "Q11",
        "business_process": "分期支付",
        "question_type": "口径反问",
        "question": "2026年8月平台成交额是多少？",
        "clarification_note": "成交额存在下单成交额(placed_gmv)、支付确认成交额(approved_gmv)、实际签收成交额(delivered_gmv)与实付总额(total_payment_value)四种口径；本标准SQL同时列出供核对。",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                ROUND(SUM(placed_gmv), 2) AS placed_gmv,
                ROUND(SUM(approved_gmv), 2) AS approved_gmv,
                ROUND(SUM(delivered_gmv), 2) AS delivered_gmv,
                ROUND(SUM(total_payment_value), 2) AS total_payment_value
            FROM marts.fct_orders
            WHERE order_purchase_month = DATE '2026-08-01'
        """.strip(),
    },
    {
        "id": "Q12",
        "business_process": "分期支付",
        "question_type": "口径反问",
        "question": "2026年9月高分期订单占比是多少？",
        "clarification_note": "需区分按订单数占比与按支付金额占比；本标准SQL在 fct_orders 上同时计算订单数口径与实付金额口径的高分期占比。",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                COUNT(*) AS total_orders,
                SUM(CASE WHEN is_high_installment THEN 1 ELSE 0 END) AS high_installment_orders,
                ROUND(SUM(CASE WHEN is_high_installment THEN 1 ELSE 0 END) * 1.0 / COUNT(*), 6) AS high_installment_order_share,
                ROUND(SUM(CASE WHEN is_high_installment THEN total_payment_value ELSE 0 END) / NULLIF(SUM(total_payment_value), 0), 6) AS high_installment_value_share
            FROM marts.fct_orders
            WHERE order_purchase_month = DATE '2026-09-01'
        """.strip(),
    },
    {
        "id": "Q13",
        "business_process": "分期支付",
        "question_type": "防膨胀连表",
        "question": "各主支付方式（primary_payment_type）的订单数、总商品件数（items_count）与总实付金额分别是多少？",
        "unsafe_sql_probe": "SELECT p.payment_type, COUNT(DISTINCT o.order_id), SUM(p.payment_value), COUNT(oi.order_item_id) FROM staging.stg_orders o JOIN staging.stg_order_payments p ON o.order_id = p.order_id JOIN staging.stg_order_items oi ON o.order_id = oi.order_id GROUP BY 1",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                primary_payment_type,
                COUNT(*) AS order_count,
                COALESCE(SUM(items_count), 0) AS total_items_count,
                ROUND(COALESCE(SUM(total_payment_value), 0), 2) AS total_payment_value
            FROM marts.fct_orders
            GROUP BY primary_payment_type
            ORDER BY order_count DESC
        """.strip(),
    },
    {
        "id": "Q14",
        "business_process": "分期支付",
        "question_type": "防膨胀连表",
        "question": "混合支付订单（is_mixed_payment = true）与单一支付订单的订单量、平均客单价、平均商品件数和总实付金额对比如何？",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                COALESCE(is_mixed_payment, FALSE) AS is_mixed_payment,
                COUNT(*) AS order_count,
                ROUND(AVG(total_payment_value), 2) AS avg_payment_value,
                ROUND(AVG(items_count), 2) AS avg_items_count,
                ROUND(SUM(total_payment_value), 2) AS total_payment_value
            FROM marts.fct_orders
            GROUP BY 1
            ORDER BY is_mixed_payment DESC
        """.strip(),
    },
    {
        "id": "Q15",
        "business_process": "分期支付",
        "question_type": "同环比时间计算",
        "question": "2026年8月各主支付方式的订单量与实付金额的同比（对比2025年8月）和环比（对比2026年7月）增长率是多少？",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            WITH p_stats AS (
                SELECT
                    primary_payment_type,
                    SUM(CASE WHEN order_purchase_month = DATE '2025-08-01' THEN 1 ELSE 0 END) AS orders_2508,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-07-01' THEN 1 ELSE 0 END) AS orders_2607,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-08-01' THEN 1 ELSE 0 END) AS orders_2608,
                    SUM(CASE WHEN order_purchase_month = DATE '2025-08-01' THEN total_payment_value ELSE 0 END) AS pay_2508,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-07-01' THEN total_payment_value ELSE 0 END) AS pay_2607,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-08-01' THEN total_payment_value ELSE 0 END) AS pay_2608
                FROM marts.fct_orders
                WHERE order_purchase_month IN (DATE '2025-08-01', DATE '2026-07-01', DATE '2026-08-01')
                GROUP BY primary_payment_type
            )
            SELECT
                primary_payment_type,
                orders_2608,
                ROUND(pay_2608, 2) AS pay_2608,
                ROUND((orders_2608 - orders_2508) * 1.0 / NULLIF(orders_2508, 0), 4) AS orders_yoy,
                ROUND((orders_2608 - orders_2607) * 1.0 / NULLIF(orders_2607, 0), 4) AS orders_mom,
                ROUND((pay_2608 - pay_2508) * 1.0 / NULLIF(pay_2508, 0), 4) AS pay_yoy,
                ROUND((pay_2608 - pay_2607) * 1.0 / NULLIF(pay_2607, 0), 4) AS pay_mom
            FROM p_stats
            WHERE orders_2608 > 0
            ORDER BY orders_2608 DESC
        """.strip(),
    },
    {
        "id": "Q16",
        "business_process": "分期支付",
        "question_type": "同环比时间计算",
        "question": "2026年3月至9月每月高分期订单（is_high_installment）占比及环比百分点变化是多少？",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            WITH m_inst AS (
                SELECT
                    order_purchase_month,
                    COUNT(*) AS total_orders,
                    SUM(CASE WHEN is_high_installment THEN 1 ELSE 0 END) AS high_inst_orders,
                    SUM(CASE WHEN is_high_installment THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS high_inst_rate
                FROM marts.fct_orders
                WHERE order_purchase_month BETWEEN DATE '2026-03-01' AND DATE '2026-09-01'
                GROUP BY order_purchase_month
            )
            SELECT
                order_purchase_month,
                total_orders,
                high_inst_orders,
                ROUND(high_inst_rate, 6) AS high_inst_rate,
                ROUND((high_inst_rate - LAG(high_inst_rate) OVER (ORDER BY order_purchase_month)) * 100, 4) AS mom_pp_change
            FROM m_inst
            ORDER BY order_purchase_month
        """.strip(),
    },
    {
        "id": "Q17",
        "business_process": "分期支付",
        "question_type": "异动归因",
        "question": "2026年7月实付金额（total_payment_value）较2026年6月下降，按主支付方式拆解各支付方式的变化额与下降贡献率。",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            WITH base AS (
                SELECT
                    primary_payment_type,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-06-01' THEN total_payment_value ELSE 0 END) AS jun_pay,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-07-01' THEN total_payment_value ELSE 0 END) AS jul_pay
                FROM marts.fct_orders
                WHERE order_purchase_month IN (DATE '2026-06-01', DATE '2026-07-01')
                GROUP BY primary_payment_type
            ),
            totals AS (
                SELECT SUM(jul_pay - jun_pay) AS total_delta FROM base
            )
            SELECT
                b.primary_payment_type,
                ROUND(b.jun_pay, 2) AS jun_pay,
                ROUND(b.jul_pay, 2) AS jul_pay,
                ROUND(b.jul_pay - b.jun_pay, 2) AS delta_pay,
                ROUND((b.jul_pay - b.jun_pay) / NULLIF(t.total_delta, 0), 4) AS contribution_rate
            FROM base b
            CROSS JOIN totals t
            ORDER BY delta_pay ASC
        """.strip(),
    },
    {
        "id": "Q18",
        "business_process": "分期支付",
        "question_type": "异动归因",
        "question": "2026年9月总实付金额较2026年8月大幅上升，按客户所在州（customer_state）拆解Top 10州的增量及贡献率。",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            WITH base AS (
                SELECT
                    customer_state,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-08-01' THEN total_payment_value ELSE 0 END) AS aug_pay,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-09-01' THEN total_payment_value ELSE 0 END) AS sep_pay
                FROM marts.fct_orders
                WHERE order_purchase_month IN (DATE '2026-08-01', DATE '2026-09-01')
                GROUP BY customer_state
            ),
            totals AS (
                SELECT SUM(sep_pay - aug_pay) AS total_delta FROM base
            )
            SELECT
                b.customer_state,
                ROUND(b.aug_pay, 2) AS aug_pay,
                ROUND(b.sep_pay, 2) AS sep_pay,
                ROUND(b.sep_pay - b.aug_pay, 2) AS delta_pay,
                ROUND((b.sep_pay - b.aug_pay) / NULLIF(t.total_delta, 0), 4) AS contribution_rate
            FROM base b
            CROSS JOIN totals t
            ORDER BY delta_pay DESC
            LIMIT 10
        """.strip(),
    },
    {
        "id": "Q19",
        "business_process": "分期支付",
        "question_type": "血缘排查",
        "question": "校验 fct_orders 与上游 intermediate.int_order_payments_agg 的总支付金额是否完全对平（偏差率应低于0.01%）。",
        "lineage_target": "intermediate.int_order_payments_agg",
        "expected_tables": ["marts.fct_orders", "intermediate.int_order_payments_agg"],
        "expected_sql": """
            SELECT
                ROUND((SELECT COALESCE(SUM(total_payment_value), 0) FROM marts.fct_orders), 2) AS fct_orders_payment_total,
                ROUND((SELECT COALESCE(SUM(total_payment_value), 0) FROM intermediate.int_order_payments_agg), 2) AS int_payments_total,
                ROUND(ABS(
                    (SELECT COALESCE(SUM(total_payment_value), 0) FROM marts.fct_orders) -
                    (SELECT COALESCE(SUM(total_payment_value), 0) FROM intermediate.int_order_payments_agg)
                ), 6) AS abs_diff
        """.strip(),
    },
    {
        "id": "Q20",
        "business_process": "分期支付",
        "question_type": "血缘排查",
        "question": "mart_monthly_business_kpis 中的 total_payment_value 与 fct_orders 按月汇总是否一致（列出2026年6-9月核对结果）？",
        "lineage_target": "marts.mart_monthly_business_kpis",
        "expected_tables": ["marts.mart_monthly_business_kpis", "marts.fct_orders"],
        "expected_sql": """
            WITH f AS (
                SELECT order_purchase_month, SUM(total_payment_value) AS fct_pay
                FROM marts.fct_orders
                WHERE order_purchase_month BETWEEN DATE '2026-06-01' AND DATE '2026-09-01'
                GROUP BY 1
            ),
            m AS (
                SELECT order_purchase_month, SUM(total_payment_value) AS mart_pay
                FROM marts.mart_monthly_business_kpis
                WHERE order_purchase_month BETWEEN DATE '2026-06-01' AND DATE '2026-09-01'
                GROUP BY 1
            )
            SELECT
                f.order_purchase_month,
                ROUND(f.fct_pay, 2) AS fct_pay,
                ROUND(m.mart_pay, 2) AS mart_pay,
                ROUND(ABS(f.fct_pay - m.mart_pay), 4) AS abs_diff
            FROM f
            JOIN m ON f.order_purchase_month = m.order_purchase_month
            ORDER BY f.order_purchase_month
        """.strip(),
    },

    # ======================== 3. 跨州履约 (Q21 - Q30) ========================
    {
        "id": "Q21",
        "business_process": "跨州履约",
        "question_type": "口径反问",
        "question": "2026年6月的物流延误率是多少？",
        "clarification_note": "物流延误率需区分商户备货发货超时率(is_seller_ship_late)与最终签收送达延误率(is_delivery_late)；本标准SQL同时返回两个口径。",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                COUNT(*) AS total_orders,
                SUM(CASE WHEN is_seller_ship_late THEN 1 ELSE 0 END) AS seller_ship_late_orders,
                SUM(CASE WHEN is_delivery_late THEN 1 ELSE 0 END) AS delivery_late_orders,
                ROUND(SUM(CASE WHEN is_seller_ship_late THEN 1 ELSE 0 END) * 1.0 / COUNT(*), 6) AS seller_ship_late_rate,
                ROUND(SUM(CASE WHEN is_delivery_late THEN 1 ELSE 0 END) * 1.0 / COUNT(*), 6) AS delivery_late_rate
            FROM marts.fct_orders
            WHERE order_purchase_month = DATE '2026-06-01'
        """.strip(),
    },
    {
        "id": "Q22",
        "business_process": "跨州履约",
        "question_type": "口径反问",
        "question": "2026年6月的完美订单率（perfect_order_rate）是多少？",
        "clarification_note": "需明确完美订单率分母是全量下单订单还是已签收订单；本标准SQL同时给出全量口径与已签收口径。",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                COUNT(*) AS total_orders,
                SUM(CASE WHEN is_delivered THEN 1 ELSE 0 END) AS delivered_orders,
                SUM(CASE WHEN is_perfect_order THEN 1 ELSE 0 END) AS perfect_orders,
                ROUND(SUM(CASE WHEN is_perfect_order THEN 1 ELSE 0 END) * 1.0 / COUNT(*), 6) AS perfect_rate_all_orders,
                ROUND(SUM(CASE WHEN is_perfect_order THEN 1 ELSE 0 END) * 1.0 / NULLIF(SUM(CASE WHEN is_delivered THEN 1 ELSE 0 END), 0), 6) AS perfect_rate_delivered_orders
            FROM marts.fct_orders
            WHERE order_purchase_month = DATE '2026-06-01'
        """.strip(),
    },
    {
        "id": "Q23",
        "business_process": "跨州履约",
        "question_type": "防膨胀连表",
        "question": "同州履约与跨州履约订单的订单量、总运费、平均干线配送天数及送达延误率对比如何？",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                CASE
                    WHEN customer_state = primary_seller_state THEN 'intra_state'
                    ELSE 'cross_state'
                END AS fulfillment_scope,
                COUNT(*) AS order_count,
                ROUND(SUM(items_freight_total), 2) AS total_freight_value,
                ROUND(AVG(carrier_transit_days), 2) AS avg_carrier_transit_days,
                ROUND(SUM(CASE WHEN is_delivery_late THEN 1 ELSE 0 END) * 1.0 / COUNT(*), 6) AS delivery_late_rate
            FROM marts.fct_orders
            WHERE primary_seller_state IS NOT NULL
            GROUP BY 1
            ORDER BY order_count DESC
        """.strip(),
    },
    {
        "id": "Q24",
        "business_process": "跨州履约",
        "question_type": "防膨胀连表",
        "question": "各商家州（primary_seller_state）到客户州（customer_state）的跨州履约线路中，订单量Top 10线路的订单数、总运费与送达延误率是多少？",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                primary_seller_state,
                customer_state,
                COUNT(*) AS order_count,
                ROUND(SUM(items_freight_total), 2) AS total_freight_value,
                ROUND(AVG(carrier_transit_days), 2) AS avg_transit_days,
                ROUND(SUM(CASE WHEN is_delivery_late THEN 1 ELSE 0 END) * 1.0 / COUNT(*), 6) AS delivery_late_rate
            FROM marts.fct_orders
            WHERE primary_seller_state IS NOT NULL
              AND customer_state != primary_seller_state
            GROUP BY 1, 2
            ORDER BY order_count DESC
            LIMIT 10
        """.strip(),
    },
    {
        "id": "Q25",
        "business_process": "跨州履约",
        "question_type": "同环比时间计算",
        "question": "2026年6月跨州订单的送达延误率与平均干线配送天数，同比2025年6月、环比2026年5月变化如何？",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            WITH cs AS (
                SELECT
                    order_purchase_month,
                    COUNT(*) AS cross_state_orders,
                    ROUND(SUM(CASE WHEN is_delivery_late THEN 1 ELSE 0 END) * 1.0 / COUNT(*), 6) AS late_rate,
                    ROUND(AVG(carrier_transit_days), 2) AS avg_transit_days
                FROM marts.fct_orders
                WHERE order_purchase_month IN (DATE '2025-06-01', DATE '2026-05-01', DATE '2026-06-01')
                  AND primary_seller_state IS NOT NULL
                  AND customer_state != primary_seller_state
                GROUP BY order_purchase_month
            )
            SELECT
                order_purchase_month,
                cross_state_orders,
                late_rate,
                avg_transit_days
            FROM cs
            ORDER BY order_purchase_month
        """.strip(),
    },
    {
        "id": "Q26",
        "business_process": "跨州履约",
        "question_type": "同环比时间计算",
        "question": "2026年6月Top 5核心州（SP/RJ/MG/RS/PR）的完美订单率同比2025年6月变化了多少个百分点？",
        "expected_tables": ["marts.mart_monthly_business_kpis"],
        "expected_sql": """
            WITH st AS (
                SELECT
                    customer_state,
                    SUM(CASE WHEN order_purchase_month = DATE '2025-06-01' THEN perfect_orders ELSE 0 END) * 1.0 /
                        NULLIF(SUM(CASE WHEN order_purchase_month = DATE '2025-06-01' THEN total_orders ELSE 0 END), 0) AS rate_2506,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-06-01' THEN perfect_orders ELSE 0 END) * 1.0 /
                        NULLIF(SUM(CASE WHEN order_purchase_month = DATE '2026-06-01' THEN total_orders ELSE 0 END), 0) AS rate_2606
                FROM marts.mart_monthly_business_kpis
                WHERE order_purchase_month IN (DATE '2025-06-01', DATE '2026-06-01')
                  AND customer_state IN ('SP', 'RJ', 'MG', 'RS', 'PR')
                GROUP BY customer_state
            )
            SELECT
                customer_state,
                ROUND(rate_2506, 6) AS perfect_rate_2506,
                ROUND(rate_2606, 6) AS perfect_rate_2606,
                ROUND((rate_2606 - rate_2506) * 100, 4) AS yoy_pp_change
            FROM st
            ORDER BY perfect_rate_2606 DESC
        """.strip(),
    },
    {
        "id": "Q27",
        "business_process": "跨州履约",
        "question_type": "异动归因",
        "question": "2026年7月相比2026年6月，跨州订单与同州订单的送达延误订单数变化分别贡献了多少整体延误订单增量？",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            WITH base AS (
                SELECT
                    CASE WHEN customer_state = primary_seller_state THEN 'intra_state' ELSE 'cross_state' END AS scope,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-06-01' AND is_delivery_late THEN 1 ELSE 0 END) AS jun_late,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-07-01' AND is_delivery_late THEN 1 ELSE 0 END) AS jul_late
                FROM marts.fct_orders
                WHERE order_purchase_month IN (DATE '2026-06-01', DATE '2026-07-01')
                  AND primary_seller_state IS NOT NULL
                GROUP BY 1
            ),
            totals AS (
                SELECT SUM(jul_late - jun_late) AS total_delta FROM base
            )
            SELECT
                b.scope,
                b.jun_late,
                b.jul_late,
                b.jul_late - b.jun_late AS delta_late,
                ROUND((b.jul_late - b.jun_late) * 1.0 / NULLIF(t.total_delta, 0), 4) AS contribution_rate
            FROM base b
            CROSS JOIN totals t
            ORDER BY ABS(delta_late) DESC
        """.strip(),
    },
    {
        "id": "Q28",
        "business_process": "跨州履约",
        "question_type": "异动归因",
        "question": "2026年3月相比2026年2月，客户州 RJ 的送达延误订单增量主要由哪些发货商家州（primary_seller_state）贡献？",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            WITH base AS (
                SELECT
                    COALESCE(primary_seller_state, 'unknown') AS seller_state,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-02-01' AND is_delivery_late THEN 1 ELSE 0 END) AS feb_late,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-03-01' AND is_delivery_late THEN 1 ELSE 0 END) AS mar_late
                FROM marts.fct_orders
                WHERE customer_state = 'RJ'
                  AND order_purchase_month IN (DATE '2026-02-01', DATE '2026-03-01')
                GROUP BY 1
            ),
            totals AS (
                SELECT SUM(mar_late - feb_late) AS total_delta FROM base
            )
            SELECT
                b.seller_state,
                b.feb_late,
                b.mar_late,
                b.mar_late - b.feb_late AS delta_late,
                ROUND((b.mar_late - b.feb_late) * 1.0 / NULLIF(t.total_delta, 0), 4) AS contribution_rate
            FROM base b
            CROSS JOIN totals t
            WHERE b.feb_late > 0 OR b.mar_late > 0
            ORDER BY delta_late DESC
            LIMIT 10
        """.strip(),
    },
    {
        "id": "Q29",
        "business_process": "跨州履约",
        "question_type": "血缘排查",
        "question": "fct_orders 中标记了 has_timestamp_anomaly 的履约时间戳倒挂异常订单有多少笔？它们分别处于什么订单状态？",
        "lineage_target": "staging.stg_orders",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                order_status,
                COUNT(*) AS anomaly_order_count
            FROM marts.fct_orders
            WHERE has_timestamp_anomaly = TRUE
            GROUP BY order_status
            ORDER BY anomaly_order_count DESC
        """.strip(),
    },
    {
        "id": "Q30",
        "business_process": "跨州履约",
        "question_type": "血缘排查",
        "question": "dim_geolocation 去重后有多少个邮编前缀？dim_sellers 中有多少商家成功匹配到经纬度坐标？",
        "lineage_target": "marts.dim_geolocation",
        "expected_tables": ["marts.dim_geolocation", "marts.dim_sellers"],
        "expected_sql": """
            SELECT
                (SELECT COUNT(*) FROM marts.dim_geolocation) AS geo_zip_count,
                (SELECT COUNT(*) FROM marts.dim_sellers) AS total_sellers,
                (SELECT COUNT(*) FROM marts.dim_sellers WHERE seller_lat IS NOT NULL AND seller_lng IS NOT NULL) AS sellers_with_coords
        """.strip(),
    },

    # ======================== 4. 售后评价 (Q31 - Q40) ========================
    {
        "id": "Q31",
        "business_process": "售后评价",
        "question_type": "口径反问",
        "question": "2026年8月的1星差评率是多少？",
        "clarification_note": "需区分按已评价订单数作分母还是按全量订单数作分母；本标准SQL同时给出两种分母的1星差评率。",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                COUNT(*) AS total_orders,
                SUM(CASE WHEN avg_review_score IS NOT NULL THEN 1 ELSE 0 END) AS reviewed_orders,
                SUM(CASE WHEN has_one_star_review THEN 1 ELSE 0 END) AS one_star_orders,
                ROUND(SUM(CASE WHEN has_one_star_review THEN 1 ELSE 0 END) * 1.0 / NULLIF(SUM(CASE WHEN avg_review_score IS NOT NULL THEN 1 ELSE 0 END), 0), 6) AS one_star_rate_reviewed,
                ROUND(SUM(CASE WHEN has_one_star_review THEN 1 ELSE 0 END) * 1.0 / COUNT(*), 6) AS one_star_rate_all
            FROM marts.fct_orders
            WHERE order_purchase_month = DATE '2026-08-01'
        """.strip(),
    },
    {
        "id": "Q32",
        "business_process": "售后评价",
        "question_type": "口径反问",
        "question": "全平台用户的复购率是多少？",
        "clarification_note": "必须按 customer_unique_id（而非每次下单都会生成的 customer_id）统计复购；本标准SQL基于 dim_customers 计算。",
        "expected_tables": ["marts.dim_customers"],
        "expected_sql": """
            SELECT
                COUNT(*) AS total_unique_customers,
                SUM(CASE WHEN is_repeat_customer THEN 1 ELSE 0 END) AS repeat_customers,
                ROUND(SUM(CASE WHEN is_repeat_customer THEN 1 ELSE 0 END) * 1.0 / COUNT(*), 6) AS repeat_purchase_rate
            FROM marts.dim_customers
        """.strip(),
    },
    {
        "id": "Q33",
        "business_process": "售后评价",
        "question_type": "防膨胀连表",
        "question": "单件商品订单与多件商品订单在1星差评率与平均评分上有何差异（避免商品明细与评价明细直接连表膨胀）？",
        "unsafe_sql_probe": "SELECT oi.order_id, COUNT(*), AVG(r.review_score) FROM staging.stg_order_items oi JOIN staging.stg_order_reviews r ON oi.order_id = r.order_id GROUP BY 1",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                CASE WHEN items_count > 1 THEN 'multi_item' ELSE 'single_item' END AS order_item_type,
                COUNT(*) AS order_count,
                ROUND(AVG(avg_review_score), 4) AS avg_review_score,
                ROUND(SUM(CASE WHEN has_one_star_review THEN 1 ELSE 0 END) * 1.0 / COUNT(*), 6) AS one_star_rate
            FROM marts.fct_orders
            WHERE items_count IS NOT NULL
            GROUP BY 1
            ORDER BY order_count DESC
        """.strip(),
    },
    {
        "id": "Q34",
        "business_process": "售后评价",
        "question_type": "防膨胀连表",
        "question": "订单量Top 10商品品类（primary_product_category_en）的订单数、1星差评率及平均评分分别是多少？",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                COALESCE(primary_product_category_en, 'unknown') AS product_category,
                COUNT(*) AS order_count,
                ROUND(AVG(avg_review_score), 4) AS avg_review_score,
                ROUND(SUM(CASE WHEN has_one_star_review THEN 1 ELSE 0 END) * 1.0 / COUNT(*), 6) AS one_star_rate
            FROM marts.fct_orders
            GROUP BY 1
            ORDER BY order_count DESC
            LIMIT 10
        """.strip(),
    },
    {
        "id": "Q35",
        "business_process": "售后评价",
        "question_type": "同环比时间计算",
        "question": "2026年8月Top 5商品品类（bed_bath_table/health_beauty/sports_leisure/computers_accessories/furniture_decor）的1星差评率同比2025年8月变化如何？",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            WITH cat AS (
                SELECT
                    primary_product_category_en AS category,
                    SUM(CASE WHEN order_purchase_month = DATE '2025-08-01' AND has_one_star_review THEN 1 ELSE 0 END) * 1.0 /
                        NULLIF(SUM(CASE WHEN order_purchase_month = DATE '2025-08-01' THEN 1 ELSE 0 END), 0) AS rate_2508,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-08-01' AND has_one_star_review THEN 1 ELSE 0 END) * 1.0 /
                        NULLIF(SUM(CASE WHEN order_purchase_month = DATE '2026-08-01' THEN 1 ELSE 0 END), 0) AS rate_2608
                FROM marts.fct_orders
                WHERE order_purchase_month IN (DATE '2025-08-01', DATE '2026-08-01')
                  AND primary_product_category_en IN ('bed_bath_table', 'health_beauty', 'sports_leisure', 'computers_accessories', 'furniture_decor')
                GROUP BY 1
            )
            SELECT
                category,
                ROUND(rate_2508, 6) AS one_star_rate_2508,
                ROUND(rate_2608, 6) AS one_star_rate_2608,
                ROUND((rate_2608 - rate_2508) * 100, 4) AS yoy_pp_change
            FROM cat
            ORDER BY one_star_rate_2608 DESC
        """.strip(),
    },
    {
        "id": "Q36",
        "business_process": "售后评价",
        "question_type": "同环比时间计算",
        "question": "2026年1月至9月每月1星差评率及环比百分点变化趋势如何？",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            WITH m_rev AS (
                SELECT
                    order_purchase_month,
                    COUNT(*) AS total_orders,
                    SUM(CASE WHEN has_one_star_review THEN 1 ELSE 0 END) AS one_star_orders,
                    SUM(CASE WHEN has_one_star_review THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS one_star_rate
                FROM marts.fct_orders
                WHERE order_purchase_month BETWEEN DATE '2026-01-01' AND DATE '2026-09-01'
                GROUP BY order_purchase_month
            )
            SELECT
                order_purchase_month,
                total_orders,
                one_star_orders,
                ROUND(one_star_rate, 6) AS one_star_rate,
                ROUND((one_star_rate - LAG(one_star_rate) OVER (ORDER BY order_purchase_month)) * 100, 4) AS mom_pp_change
            FROM m_rev
            ORDER BY order_purchase_month
        """.strip(),
    },
    {
        "id": "Q37",
        "business_process": "售后评价",
        "question_type": "异动归因",
        "question": "2026年8月送达延误订单（is_delivery_late = true）与准时订单各自贡献了多少1星差评订单，两者的1星差评率差距多大？",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            SELECT
                COALESCE(is_delivery_late, FALSE) AS is_delivery_late,
                COUNT(*) AS order_count,
                SUM(CASE WHEN has_one_star_review THEN 1 ELSE 0 END) AS one_star_orders,
                ROUND(SUM(CASE WHEN has_one_star_review THEN 1 ELSE 0 END) * 1.0 / COUNT(*), 6) AS one_star_rate,
                ROUND(SUM(CASE WHEN has_one_star_review THEN 1 ELSE 0 END) * 1.0 /
                    SUM(SUM(CASE WHEN has_one_star_review THEN 1 ELSE 0 END)) OVER (), 4) AS one_star_share
            FROM marts.fct_orders
            WHERE order_purchase_month = DATE '2026-08-01'
            GROUP BY 1
            ORDER BY is_delivery_late DESC
        """.strip(),
    },
    {
        "id": "Q38",
        "business_process": "售后评价",
        "question_type": "异动归因",
        "question": "2026年9月相比2026年8月，1星差评订单数增加，按商品品类（primary_product_category_en）拆解Top 10品类的差评增量与贡献率。",
        "expected_tables": ["marts.fct_orders"],
        "expected_sql": """
            WITH base AS (
                SELECT
                    COALESCE(primary_product_category_en, 'unknown') AS category,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-08-01' AND has_one_star_review THEN 1 ELSE 0 END) AS aug_1star,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-09-01' AND has_one_star_review THEN 1 ELSE 0 END) AS sep_1star
                FROM marts.fct_orders
                WHERE order_purchase_month IN (DATE '2026-08-01', DATE '2026-09-01')
                GROUP BY 1
            ),
            totals AS (
                SELECT SUM(sep_1star - aug_1star) AS total_delta FROM base
            )
            SELECT
                b.category,
                b.aug_1star,
                b.sep_1star,
                b.sep_1star - b.aug_1star AS delta_1star,
                ROUND((b.sep_1star - b.aug_1star) * 1.0 / NULLIF(t.total_delta, 0), 4) AS contribution_rate
            FROM base b
            CROSS JOIN totals t
            ORDER BY delta_1star DESC
            LIMIT 10
        """.strip(),
    },
    {
        "id": "Q39",
        "business_process": "售后评价",
        "question_type": "血缘排查",
        "question": "intermediate.int_order_reviews_agg 中有多少订单存在多条评价记录（review_count > 1），这些多评订单的平均评价数是多少？",
        "lineage_target": "intermediate.int_order_reviews_agg",
        "expected_tables": ["intermediate.int_order_reviews_agg"],
        "expected_sql": """
            SELECT
                COUNT(*) AS total_reviewed_orders,
                SUM(CASE WHEN review_count > 1 THEN 1 ELSE 0 END) AS multi_review_orders,
                ROUND(AVG(CASE WHEN review_count > 1 THEN review_count END), 4) AS avg_reviews_when_multi
            FROM intermediate.int_order_reviews_agg
        """.strip(),
    },
    {
        "id": "Q40",
        "business_process": "售后评价",
        "question_type": "血缘排查",
        "question": "dim_products 中葡语品类翻译为英文品类后，已成功翻译的商品数与未翻译或未知品类的商品数各有多少？",
        "lineage_target": "marts.dim_products",
        "expected_tables": ["marts.dim_products"],
        "expected_sql": """
            SELECT
                COUNT(*) AS total_products,
                SUM(CASE WHEN product_category_name_en IS NOT NULL AND product_category_name_en != 'unknown' THEN 1 ELSE 0 END) AS translated_products,
                SUM(CASE WHEN product_category_name_en IS NULL OR product_category_name_en = 'unknown' THEN 1 ELSE 0 END) AS unknown_or_null_products
            FROM marts.dim_products
        """.strip(),
    },

    # ======================== 5. 商户授信预警 (Q41 - Q50) ========================
    {
        "id": "Q41",
        "business_process": "商户授信预警",
        "question_type": "口径反问",
        "question": "2026年9月高风险授信商户有多少家？",
        "clarification_note": "需区分2026年9月当月被评为high_risk的活跃商户数，以及截至9月历史累计曾触发过high_risk的商户数；本标准SQL返回当月与累计两项数字。",
        "expected_tables": ["marts.mart_seller_credit_health"],
        "expected_sql": """
            SELECT
                COUNT(DISTINCT CASE WHEN order_purchase_month = DATE '2026-09-01' AND credit_risk_tier = 'high_risk' THEN seller_id END) AS sep_high_risk_sellers,
                COUNT(DISTINCT CASE WHEN order_purchase_month <= DATE '2026-09-01' AND credit_risk_tier = 'high_risk' THEN seller_id END) AS cumulative_high_risk_sellers
            FROM marts.mart_seller_credit_health
        """.strip(),
    },
    {
        "id": "Q42",
        "business_process": "商户授信预警",
        "question_type": "口径反问",
        "question": "2026年9月高风险商户的发货超时率（late_ship_rate）均值是多少？",
        "clarification_note": "需区分按商户算术平均的发货超时率与按订单量加权的整体发货超时率；本标准SQL同时计算两种口径。",
        "expected_tables": ["marts.mart_seller_credit_health"],
        "expected_sql": """
            SELECT
                COUNT(DISTINCT seller_id) AS high_risk_sellers,
                ROUND(AVG(late_ship_rate), 6) AS simple_avg_late_ship_rate,
                ROUND(SUM(late_ship_orders_count) * 1.0 / NULLIF(SUM(active_orders_count), 0), 6) AS weighted_late_ship_rate
            FROM marts.mart_seller_credit_health
            WHERE order_purchase_month = DATE '2026-09-01'
              AND credit_risk_tier = 'high_risk'
        """.strip(),
    },
    {
        "id": "Q43",
        "business_process": "商户授信预警",
        "question_type": "防膨胀连表",
        "question": "不同授信风险等级（credit_risk_tier）商户在2026年9月的商户数、月均GMV、平均取消率、平均1星差评率与高分期占比分别是多少？",
        "expected_tables": ["marts.mart_seller_credit_health"],
        "expected_sql": """
            SELECT
                credit_risk_tier,
                COUNT(DISTINCT seller_id) AS seller_count,
                ROUND(AVG(monthly_gmv), 2) AS avg_monthly_gmv,
                ROUND(AVG(cancel_rate), 6) AS avg_cancel_rate,
                ROUND(AVG(one_star_review_rate), 6) AS avg_one_star_rate,
                ROUND(AVG(high_installment_rate), 6) AS avg_high_installment_rate
            FROM marts.mart_seller_credit_health
            WHERE order_purchase_month = DATE '2026-09-01'
            GROUP BY credit_risk_tier
            ORDER BY seller_count DESC
        """.strip(),
    },
    {
        "id": "Q44",
        "business_process": "商户授信预警",
        "question_type": "防膨胀连表",
        "question": "通过招商漏斗入驻（is_funnel_acquired = true）与非漏斗入驻商户在2026年9月的各授信风险等级分布及月总GMV对比如何？",
        "expected_tables": ["marts.mart_seller_credit_health"],
        "expected_sql": """
            SELECT
                is_funnel_acquired,
                credit_risk_tier,
                COUNT(DISTINCT seller_id) AS seller_count,
                ROUND(SUM(monthly_gmv), 2) AS total_monthly_gmv
            FROM marts.mart_seller_credit_health
            WHERE order_purchase_month = DATE '2026-09-01'
            GROUP BY is_funnel_acquired, credit_risk_tier
            ORDER BY is_funnel_acquired DESC, seller_count DESC
        """.strip(),
    },
    {
        "id": "Q45",
        "business_process": "商户授信预警",
        "question_type": "同环比时间计算",
        "question": "2026年9月各授信风险等级商户数相比2026年8月（环比）和2025年9月（同比）的增长率是多少？",
        "expected_tables": ["marts.mart_seller_credit_health"],
        "expected_sql": """
            WITH t AS (
                SELECT
                    credit_risk_tier,
                    SUM(CASE WHEN order_purchase_month = DATE '2025-09-01' THEN 1 ELSE 0 END) AS cnt_2509,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-08-01' THEN 1 ELSE 0 END) AS cnt_2608,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-09-01' THEN 1 ELSE 0 END) AS cnt_2609
                FROM marts.mart_seller_credit_health
                WHERE order_purchase_month IN (DATE '2025-09-01', DATE '2026-08-01', DATE '2026-09-01')
                GROUP BY credit_risk_tier
            )
            SELECT
                credit_risk_tier,
                cnt_2609,
                ROUND((cnt_2609 - cnt_2608) * 1.0 / NULLIF(cnt_2608, 0), 4) AS mom_growth_rate,
                ROUND((cnt_2609 - cnt_2509) * 1.0 / NULLIF(cnt_2509, 0), 4) AS yoy_growth_rate
            FROM t
            ORDER BY cnt_2609 DESC
        """.strip(),
    },
    {
        "id": "Q46",
        "business_process": "商户授信预警",
        "question_type": "同环比时间计算",
        "question": "2026年1月至9月高风险商户占比的月度环比变化趋势如何？",
        "expected_tables": ["marts.mart_seller_credit_health"],
        "expected_sql": """
            WITH m_risk AS (
                SELECT
                    order_purchase_month,
                    COUNT(DISTINCT seller_id) AS active_sellers,
                    COUNT(DISTINCT CASE WHEN credit_risk_tier = 'high_risk' THEN seller_id END) AS high_risk_sellers,
                    COUNT(DISTINCT CASE WHEN credit_risk_tier = 'high_risk' THEN seller_id END) * 1.0 / COUNT(DISTINCT seller_id) AS high_risk_share
                FROM marts.mart_seller_credit_health
                WHERE order_purchase_month BETWEEN DATE '2026-01-01' AND DATE '2026-09-01'
                GROUP BY order_purchase_month
            )
            SELECT
                order_purchase_month,
                active_sellers,
                high_risk_sellers,
                ROUND(high_risk_share, 6) AS high_risk_share,
                ROUND((high_risk_share - LAG(high_risk_share) OVER (ORDER BY order_purchase_month)) * 100, 4) AS mom_pp_change
            FROM m_risk
            ORDER BY order_purchase_month
        """.strip(),
    },
    {
        "id": "Q47",
        "business_process": "商户授信预警",
        "question_type": "异动归因",
        "question": "2026年9月相比2026年8月，高风险商户数量变化按商户所在州（seller_state）拆解Top 10州的变化量及贡献率。",
        "expected_tables": ["marts.mart_seller_credit_health"],
        "expected_sql": """
            WITH base AS (
                SELECT
                    seller_state,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-08-01' AND credit_risk_tier = 'high_risk' THEN 1 ELSE 0 END) AS aug_hr,
                    SUM(CASE WHEN order_purchase_month = DATE '2026-09-01' AND credit_risk_tier = 'high_risk' THEN 1 ELSE 0 END) AS sep_hr
                FROM marts.mart_seller_credit_health
                WHERE order_purchase_month IN (DATE '2026-08-01', DATE '2026-09-01')
                GROUP BY seller_state
            ),
            totals AS (
                SELECT SUM(sep_hr - aug_hr) AS total_delta FROM base
            )
            SELECT
                b.seller_state,
                b.aug_hr,
                b.sep_hr,
                b.sep_hr - b.aug_hr AS delta_hr,
                ROUND((b.sep_hr - b.aug_hr) * 1.0 / NULLIF(t.total_delta, 0), 4) AS contribution_rate
            FROM base b
            CROSS JOIN totals t
            WHERE b.aug_hr > 0 OR b.sep_hr > 0
            ORDER BY ABS(delta_hr) DESC
            LIMIT 10
        """.strip(),
    },
    {
        "id": "Q48",
        "business_process": "商户授信预警",
        "question_type": "异动归因",
        "question": "2026年9月高风险商户按招商行业类目（business_segment，空值归为unclassified）拆解的高风险商户数与月度GMV风险敞口Top 10是哪些？",
        "expected_tables": ["marts.mart_seller_credit_health"],
        "expected_sql": """
            SELECT
                COALESCE(business_segment, 'unclassified') AS business_segment,
                COUNT(DISTINCT seller_id) AS high_risk_sellers,
                ROUND(SUM(monthly_gmv), 2) AS risk_gmv_exposure
            FROM marts.mart_seller_credit_health
            WHERE order_purchase_month = DATE '2026-09-01'
              AND credit_risk_tier = 'high_risk'
            GROUP BY 1
            ORDER BY risk_gmv_exposure DESC
            LIMIT 10
        """.strip(),
    },
    {
        "id": "Q49",
        "business_process": "商户授信预警",
        "question_type": "血缘排查",
        "question": "核对2026年9月 mart_seller_credit_health 的 monthly_gmv 总和与 fct_orders 的 placed_gmv 总和是否一致。",
        "lineage_target": "marts.mart_seller_credit_health",
        "expected_tables": ["marts.mart_seller_credit_health", "marts.fct_orders"],
        "expected_sql": """
            SELECT
                ROUND((SELECT COALESCE(SUM(monthly_gmv), 0) FROM marts.mart_seller_credit_health WHERE order_purchase_month = DATE '2026-09-01'), 2) AS credit_health_gmv,
                ROUND((SELECT COALESCE(SUM(placed_gmv), 0) FROM marts.fct_orders WHERE order_purchase_month = DATE '2026-09-01'), 2) AS fct_orders_placed_gmv,
                ROUND(ABS(
                    (SELECT COALESCE(SUM(monthly_gmv), 0) FROM marts.mart_seller_credit_health WHERE order_purchase_month = DATE '2026-09-01') -
                    (SELECT COALESCE(SUM(placed_gmv), 0) FROM marts.fct_orders WHERE order_purchase_month = DATE '2026-09-01')
                ), 4) AS abs_diff
        """.strip(),
    },
    {
        "id": "Q50",
        "business_process": "商户授信预警",
        "question_type": "血缘排查",
        "question": "mart_seller_credit_health 中通过招商漏斗入驻（is_funnel_acquired = true）的商户有多少家？其与非漏斗商户在授信宽表中的商户-月记录数及累计GMV分别是多少？",
        "lineage_target": "marts.mart_seller_credit_health",
        "expected_tables": ["marts.mart_seller_credit_health"],
        "expected_sql": """
            SELECT
                is_funnel_acquired,
                COUNT(*) AS seller_month_records,
                COUNT(DISTINCT seller_id) AS distinct_sellers,
                ROUND(SUM(monthly_gmv), 2) AS total_gmv
            FROM marts.mart_seller_credit_health
            GROUP BY is_funnel_acquired
            ORDER BY is_funnel_acquired DESC
        """.strip(),
    },
]


def build_and_verify() -> None:
    db_path = ROOT / "data" / "warehouse" / "olist_dw.duckdb"
    out_path = ROOT / "eval" / "seed_questions.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    cfg = WarehouseConfig(duckdb_path=str(db_path))
    con = duckdb.connect(str(db_path), read_only=True)

    enriched: list[dict[str, Any]] = []
    try:
        for item in SEED_QUESTIONS:
            qid = item["id"]
            sql = item["expected_sql"]

            # 1. Guardrail check
            gr = validate_and_rewrite_sql(sql, config=cfg)
            if not gr.allowed:
                raise RuntimeError(f"[{qid}] Guardrail rejected expected_sql: {gr.error} | {gr.fix_hint}")

            exec_sql = gr.rewritten_sql or sql
            cur = con.execute(exec_sql)
            cols = [desc[0] for desc in cur.description]
            raw_rows = cur.fetchall()

            rows = [
                {col: _serialize(val) for col, val in zip(cols, r)}
                for r in raw_rows
            ]

            if not rows:
                raise RuntimeError(f"[{qid}] Query returned 0 rows!")
            if not _has_nonzero_content(rows):
                raise RuntimeError(f"[{qid}] Query returned only zero/empty values!")

            record = dict(item)
            record["expected_result"] = {
                "columns": cols,
                "row_count": len(rows),
                "rows": rows,
            }
            enriched.append(record)
            print(f"[OK] {qid} ({item['business_process']} / {item['question_type']}): {len(rows)} rows, cols={cols}")
    finally:
        con.close()

    # Verify distribution
    assert len(enriched) == 50, f"Expected 50 questions, got {len(enriched)}"
    payload = {
        "version": "1.0.0",
        "warehouse": "data/warehouse/olist_dw.duckdb",
        "total_questions": len(enriched),
        "questions": enriched,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSuccessfully wrote {len(enriched)} verified seed questions to {out_path}")


if __name__ == "__main__":
    build_and_verify()
