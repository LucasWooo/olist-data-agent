"""Core 12 Olist business test prompts and executive diagnostic report builder for the 70/30 Cockpit."""

from __future__ import annotations

from typing import Any

OLIST_PROMPT_CATEGORIES: dict[str, list[dict[str, str]]] = {
    "经营增长 (3)": [
        {
            "id": "p1",
            "short": "月度 GMV / 订单量 / 客单价趋势",
            "prompt": "统计近一年每月的实际签收成交额（GMV）趋势、已履约订单量以及客单价（AOV），剔除已取消的订单。",
        },
        {
            "id": "p2",
            "short": "Top 10 品类销售额与均价",
            "prompt": "列出销售额排名前 10 的商品一级类目（英文类目名），并对比它们的平均客单价和销量。",
        },
        {
            "id": "p3",
            "short": "支付方式占比与分期金额关系",
            "prompt": "分析不同支付方式（信用卡、Boleto 银行票据、代金券）的订单占比，以及信用卡分期期数（1到10期）与订单金额的关系。",
        },
    ],
    "物流差评 (4)": [
        {
            "id": "p4",
            "short": "差评率拆解：延迟 vs 准时评分",
            "prompt": "为什么 1 星和 2 星差评率上升？请按‘是否延迟交付’拆解两组订单的平均评分。",
        },
        {
            "id": "p5",
            "short": "延迟交付率 Top 5 买家州",
            "prompt": "找出延迟交付率最高的前 5 个买家所在州（customer_state），对比它们的平均实际送达天数与延迟率。",
        },
        {
            "id": "p6",
            "short": "同州 vs 跨州运费占比与耗时",
            "prompt": "对比‘同州配送’（买家与卖家在同一州）和‘跨州配送’的平均运费占比（运费/商品价格）及平均物流耗时。",
        },
        {
            "id": "p7",
            "short": "物流准时但差评率高的品类",
            "prompt": "哪些商品类目的差评率最高，但它们的物流却是准时的？（用于定位商品自身质量/描述不符问题）",
        },
    ],
    "留存商家 (2)": [
        {
            "id": "p8",
            "short": "全局复购率及复购集中品类",
            "prompt": "计算 Olist 平台的整体复购率（基于 customer_unique_id 统计下单大于 1 次的用户占比），复购用户主要集中在哪些品类？",
        },
        {
            "id": "p9",
            "short": "Top 10 卖家发货时效达标评估",
            "prompt": "找出营收排名前 10 的卖家（seller_id），评估他们的备货发货时效（订单审核通过到交付给承运商）是否达标。",
        },
    ],
    "预测报告 (3)": [
        {
            "id": "p10",
            "short": "模拟：跨州物流缩短 2 天评分提升",
            "prompt": "如果将跨州订单的平均物流时间缩短 2 天，根据历史延迟分桶数据估算整体客户评分能提升多少？",
        },
        {
            "id": "p11",
            "short": "生成《月度经营与履约诊断简报》",
            "prompt": "基于当前筛选条件，总结 Olist 巴西大区的成交增长、履约准时率与商户授信风险诊断结论。",
        },
        {
            "id": "p12",
            "short": "各州干线物流延误与高风险榜",
            "prompt": "各州干线物流延误率对比是多少？哪些州属于下月高风险履约预警地区？",
        },
    ],
}


def build_executive_markdown_report(
    *,
    scope_label: str,
    period_label: str,
    kpi: dict[str, Any],
    top_risk_state: dict[str, Any] | None = None,
) -> str:
    """Build a ready-to-share Markdown diagnostic brief from live DuckDB cockpit KPIs."""
    risk_line = (
        f"- 当前最高风险重点州：**{top_risk_state['state_name']} ({top_risk_state['state_code']})**，"
        f"延迟交付率 **{top_risk_state['late_delivery_rate_pct']:.1f}%**，"
        f"运费占比 **{top_risk_state['freight_ratio_pct']:.1f}%**，"
        f"1 星差评率 **{top_risk_state['one_star_rate_pct']:.1f}%**。"
        if top_risk_state
        else "- 当前筛选范围内暂无极端延迟异动州。"
    )
    return (
        f"# Olist 巴西大区月度经营与履约诊断简报\n\n"
        f"- **统计范围**：{scope_label} ｜ **时间口径**：{period_label}\n"
        f"- **核心北极星指标**：\n"
        f"  - 总成交额 (GMV)：**{kpi['gmv_str']}**（有效订单 {kpi['valid_orders']:,} 笔，已剔除 `canceled`）\n"
        f"  - 履约准时率：**{kpi['on_time_rate_pct']:.1f}%**（延迟交付率 {kpi['late_rate_pct']:.1f}%）\n"
        f"  - 平均客户评分：**{kpi['avg_review_score']:.2f} / 5.0**（1 星差评占比 {kpi['one_star_rate_pct']:.1f}%）\n"
        f"  - 客户复购率：**{kpi['repeat_rate_pct']:.2f}%**（{kpi['repeat_customers']:,} 复购客，`customer_unique_id` 口径）\n\n"
        f"## 一、履约与差评风险巡检\n"
        f"{risk_line}\n"
        f"- 历史数据表明：订单延迟超过 3 天后，客户评分出现断崖式下跌，履约延误是 1 星差评的首要驱动因子。\n\n"
        f"## 二、支付结构与区域运费特征\n"
        f"- 当前范围平均运费占比为 **{kpi['freight_ratio_pct']:.1f}%**；巴西北部跨州干线运费占比显著高于圣保罗 (SP) 同州配送。\n"
        f"- 信用卡分期（1–10 期）是拉动高客单品类的核心支付工具。\n\n"
        f"## 三、高优运营行动建议\n"
        f"1. 针对延迟交付率偏高的重点州试点前置中转仓或优化跨州干线承运商 SLA。\n"
        f"2. 对备货延误率超 5% 且 1 星差评率偏高的商户在《商户授信风控》视图中启用贷中预警。\n"
    )
