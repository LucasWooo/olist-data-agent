"""Olist Data Agent — BI-First Cockpit, Governance & Self-Evolving Analytics Platform."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
load_dotenv(ROOT_DIR / ".env", override=False)

from agent.client import DataAgentClient, LLMConfig, fetch_available_models, redact_secrets, save_default_model
from agent.disambiguator import DisambiguationResult
from eval.question_bank import QuestionBank, QuestionVerificationError
from mcp_server.config import WarehouseConfig, load_config
from mcp_server.drilldown import (
    extract_sql_trust_summary,
    get_legal_drilldown_dimensions,
    rewrite_sql_for_drilldown,
)
from mcp_server.evolution_store import EvolutionStore, EvolutionValidationError
from mcp_server.metrics_store import MetricDefinition, MetricsStore, MetricValidationError
from mcp_server.profiler import profile_duckdb
from web.charts import build_lineage_mermaid, render_attribution_charts, render_mini_plotly_from_rows
from web.copilot_prompts import OLIST_PROMPT_CATEGORIES, build_executive_markdown_report
from web.data_access import (
    BRAZIL_STATE_NAMES,
    get_anomaly_radar,
    get_available_periods,
    get_certified_metrics_snapshot,
    get_cockpit_kpi_cards,
    get_delay_vs_score_curve,
    get_dual_pane_kpi_summary,
    get_late_orders_sample,
    get_payment_and_installment_stats,
    get_state_geo_overview,
    query_df,
)
from web.decomposition_tree import render_decomp_tree_dialog
from web.offline_demo import offline_demo_hook

st.set_page_config(
    page_title="Olist 经营驾驶舱与智能问数平台",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="collapsed",
)


def _inject_unified_shell_css() -> None:
    """Inject minimal non-invasive CSS using Streamlit native theme variables for Light/Dark parity."""
    st.markdown(
        """
        <style>
        section[data-testid="stSidebar"],
        [data-testid="collapsedControl"],
        [data-testid="stSidebarCollapsedControl"] {
            display: none !important;
        }
        .stApp {
            background-color: var(--background-color);
            color: var(--text-color);
        }
        section[data-testid="stMain"] .block-container {
            padding-top: 0.75rem;
            padding-bottom: 1.5rem;
            max-width: 100%;
        }
        div[data-testid="stVerticalBlockBorderWrapper"] {
            background-color: var(--secondary-background-color);
            border-radius: 12px !important;
            border: 1px solid rgba(128, 128, 128, 0.22) !important;
            box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04);
        }
        div[data-testid="stMetric"] {
            background: transparent;
            font-variant-numeric: tabular-nums;
        }
        div[data-testid="stMetricValue"] {
            font-size: 1.45rem !important;
            font-weight: 700 !important;
            color: var(--text-color);
            font-variant-numeric: tabular-nums;
        }
        div[data-testid="stMetricDelta"] {
            font-variant-numeric: tabular-nums;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _navigate_to(target_view: str) -> None:
    """Switch top capsule navigation view via pending state (safe before widget instantiation)."""
    st.session_state.active_view = target_view
    st.session_state["_pending_active_view"] = target_view
    st.rerun()


def _init_session_state() -> None:
    defaults: dict[str, Any] = {
        "chat_history": [],
        "pending_disambiguation": None,
        "pending_question": None,
        "session_model": "",
        "session_available_models": [],
        "session_models_error": None,
        "profile_result": None,
        "pending_attribution_req": None,
        "last_quick_attribution": None,
        "prefilled_chat_question": None,
        "lineage_focus_target": None,
        "lineage_focus_banner": None,
        "cockpit_state_filter": "ALL",
        "cockpit_period_scope": "all",
        "cockpit_pay_tab": "share",
        "cockpit_copilot_messages": [],
        "pinned_dashboard_charts": [],
        "active_pinned_chart_id": None,
        "shell_copilot_open": True,
        "shell_locked_metric": None,
        "shell_locked_slice": None,
        "active_view": "cockpit",
        "pbi_expanded_l1": "delivered_orders_count",
        "pbi_ai_trace_active": True,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


def _get_config() -> WarehouseConfig:
    return load_config()


def _build_agent(cfg: WarehouseConfig) -> tuple[DataAgentClient, bool]:
    load_dotenv(ROOT_DIR / ".env", override=False)
    model = st.session_state.session_model.strip() or None
    llm_cfg = LLMConfig.from_env(model=model)
    is_live_llm = llm_cfg.is_configured
    hook = None if is_live_llm else offline_demo_hook
    client = DataAgentClient(config=cfg, llm_config=llm_cfg, llm_hook=hook)
    return client, is_live_llm


def _load_json_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    data = json.loads(text)
    return data if isinstance(data, dict) else {}


def _jump_to_lineage(target_node: str, gov_page: Any) -> None:
    st.session_state.lineage_focus_target = target_node
    st.session_state.lineage_focus_banner = target_node
    _navigate_to(gov_page)


@st.dialog("📋 延迟交付高风险订单明细", width="large")
def _render_late_orders_dialog(
    db_path: str,
    period_scope: str,
    target_period: str,
    state_code: str,
) -> None:
    scope_txt = "全部 27 州" if state_code == "ALL" else f"{state_code} · {BRAZIL_STATE_NAMES.get(state_code, state_code)}"
    st.caption(f"当前筛选范围：**{scope_txt}** ｜ 数据源：`marts.fct_orders`（已剔除 `canceled` 及时间倒挂脏数据）")
    df_late = get_late_orders_sample(db_path, period_scope, target_period, state_code, limit=25)
    if df_late.empty:
        st.info("当前筛选条件下无高延迟交付订单。")
    else:
        st.dataframe(df_late, use_container_width=True, hide_index=True)
    if st.button("关闭", key="close_late_orders_modal_btn"):
        st.rerun()


@st.dialog("📄 《巴西大区月度经营与履约诊断简报》预览", width="large")
def _render_export_report_dialog(md_report: str) -> None:
    st.markdown(md_report)
    st.divider()
    c1, c2 = st.columns([1.4, 1.0])
    c1.download_button(
        "⬇️ 下载 Markdown 诊断简报 (.md)",
        data=md_report.encode("utf-8"),
        file_name="olist_executive_diagnostic_brief.md",
        mime="text/markdown",
        use_container_width=True,
    )
    if c2.button("关闭", key="close_export_report_modal_btn", use_container_width=True):
        st.rerun()


def _execute_cockpit_copilot_question(
    agent: DataAgentClient,
    question: str,
    state_code: str,
) -> None:
    """Run a real DuckDB question through DataAgentClient, automatically injecting active state context."""
    q_clean = question.strip()
    if not q_clean:
        return
    effective_q = q_clean
    ctx_badge: str | None = None
    if state_code and state_code != "ALL":
        st_name = BRAZIL_STATE_NAMES.get(state_code, state_code)
        ctx_badge = f"customer_state = '{state_code}' ({st_name})"
        if state_code not in q_clean and st_name not in q_clean:
            effective_q = f"针对巴西 {state_code} 州（{st_name}）：{q_clean}"

    try:
        res = agent.ask(effective_q)
        payload = res.to_dict()
        payload["display_question"] = q_clean
        payload["context_badge"] = ctx_badge
        payload["msg_id"] = f"cmsg_{len(st.session_state.cockpit_copilot_messages) + 1}"
        st.session_state.cockpit_copilot_messages.append(payload)
    except Exception as exc:
        st.session_state.cockpit_copilot_messages.append(
            {
                "msg_id": f"cmsg_{len(st.session_state.cockpit_copilot_messages) + 1}",
                "status": "error",
                "display_question": q_clean,
                "question": effective_q,
                "context_badge": ctx_badge,
                "answer": f"查询失败：{redact_secrets(str(exc), [agent.llm_config.api_key])}",
                "rows": [],
                "sql": None,
            }
        )


def _pin_copilot_msg_to_canvas(msg: dict[str, Any]) -> None:
    """Pin an inline Copilot chart result to the left canvas dynamic extension slot."""
    mid = str(msg.get("msg_id") or f"pin_{len(st.session_state.pinned_dashboard_charts) + 1}")
    existing_ids = [p["id"] for p in st.session_state.pinned_dashboard_charts]
    if mid not in existing_ids:
        title = str(msg.get("display_question") or msg.get("question") or "Agent 分析图表")
        st.session_state.pinned_dashboard_charts.append(
            {
                "id": mid,
                "title": title[:34] + ("…" if len(title) > 34 else ""),
                "note": str(msg.get("answer") or "")[:180],
                "rows": list(msg.get("rows") or []),
                "sql": msg.get("sql") or "",
            }
        )
    st.session_state.active_pinned_chart_id = mid


def _set_cockpit_state(code: str) -> None:
    """Queue active Brazil state update before widget instantiation on next rerun."""
    st.session_state.cockpit_state_filter = code
    st.session_state["_pending_cockpit_state"] = code


def _on_top_state_select_change() -> None:
    st.session_state.cockpit_state_filter = st.session_state.get("cockpit_state_select_top", "ALL")


def _render_inline_copilot_panel(
    cfg: WarehouseConfig,
    agent: DataAgentClient,
    active_state: str,
    chat_page: Any,
    gov_page: Any,
) -> None:
    """Right 30% persistent Olist Data Agent Copilot pane with bidirectional state sync, CoT & Pin."""
    with st.container(border=True):
        h1, h2 = st.columns([4.2, 1.0])
        h1.markdown("### 🤖 智能分析副驾")
        h1.markdown(":green-badge[● 数据引擎就绪]")
        if h2.button("🔄", key="cockpit_copilot_reset_btn", help="清空对话", use_container_width=True):
            st.session_state.cockpit_copilot_messages = []
            st.rerun()

        # Bidirectional context tag bar (Left Canvas -> Right Copilot)
        if active_state and active_state != "ALL":
            st_name = BRAZIL_STATE_NAMES.get(active_state, active_state)
            ctx_c1, ctx_c2 = st.columns([4.0, 1.2])
            ctx_c1.info(f"🔗 当前聚焦：**{st_name}**")
            if ctx_c2.button("清除 ×", key="cockpit_clear_ctx_btn", use_container_width=True):
                _set_cockpit_state("ALL")
                st.rerun()

        # Conversation & collapsible CoT stream
        msgs = st.session_state.cockpit_copilot_messages
        stream_box = st.container(height=470, border=False)
        with stream_box:
            if not msgs:
                st.caption("💬 点击左侧任意州瓷砖挂载上下文，或点击下方 **12 条核心测试 Prompt** 立即查数并固定图表至左侧画布。")
                if st.button(
                    "⚡ 示范：为什么 RJ 州延迟交付导致差评高？",
                    key="cockpit_seed_demo_q",
                    use_container_width=True,
                ):
                    _execute_cockpit_copilot_question(
                        agent,
                        "各州干线物流延误率对比是多少？重点对比 RJ 州与全国水平",
                        "RJ",
                    )
                    st.rerun()
            else:
                evo = EvolutionStore(config=cfg)
                pinned_ids = {p["id"] for p in st.session_state.pinned_dashboard_charts}
                for m_idx, msg in enumerate(msgs):
                    mid = msg.get("msg_id") or f"cmsg_{m_idx}"
                    with st.chat_message("user"):
                        if msg.get("context_badge"):
                            st.caption(f"📎 {msg['context_badge']}")
                        st.write(msg.get("display_question") or msg.get("question") or "")
                    with st.chat_message("assistant"):
                        sql_txt = msg.get("sql") or ""
                        rows = msg.get("rows") or []
                        top_c1, top_c2 = st.columns([2.6, 1.6])
                        if sql_txt:
                            tsum = extract_sql_trust_summary(sql_txt, config=cfg)
                            badge_md = ":green-badge[✓ 口径已校验]" if tsum["guardrail_passed"] else ":red-badge[✗ 校验未通过]"
                            top_c1.markdown(badge_md)
                        else:
                            top_c1.markdown(":gray-badge[智能回答]")

                        if rows:
                            is_pinned = mid in pinned_ids
                            pin_lbl = "✓ 已固定" if is_pinned else "📌 固定到画布"
                            if top_c2.button(pin_lbl, key=f"copilot_pin_{mid}_{m_idx}", use_container_width=True):
                                _pin_copilot_msg_to_canvas(msg)
                                st.rerun()

                        # Collapsible Chain-of-Thought & transparent SQL
                        with st.expander("ℹ️ 数据口径与算法校验", expanded=False):
                            tables_rec = msg.get("tables_recalled") or []
                            st.caption(
                                f"底层表：`{tables_rec}` ｜ 执行次数：`{msg.get('attempts_used', 1)}` ｜ 已剔除取消单"
                            )
                            if sql_txt:
                                st.code(sql_txt, language="sql")

                        if rows:
                            render_mini_plotly_from_rows(
                                rows,
                                title=(msg.get("display_question") or "查询结果")[:22],
                                height=195,
                            )

                        st.markdown(f"**结论：** {msg.get('answer', '')}")

                        if sql_txt and msg.get("status") == "ok":
                            fb1, fb2 = st.columns(2)
                            if fb1.button("⭐ 沉淀自进化", key=f"copilot_evo_{mid}_{m_idx}", use_container_width=True):
                                try:
                                    evo.promote_few_shot(
                                        msg.get("display_question") or msg.get("question") or "",
                                        sql_txt,
                                        score=0.95,
                                        tags=list(msg.get("tables_recalled") or []),
                                        config=cfg,
                                    )
                                    st.success("已沉淀至自进化记忆！")
                                except EvolutionValidationError as exc:
                                    st.warning(str(exc))
                            if fb2.button("🕸️ 血缘溯源", key=f"copilot_lin_{mid}_{m_idx}", use_container_width=True):
                                tlist = extract_sql_trust_summary(sql_txt, config=cfg).get("tables") or []
                                if tlist:
                                    _jump_to_lineage(tlist[0], gov_page)

        st.divider()
        st.markdown("**💡 猜你想问**")
        cat_keys = list(OLIST_PROMPT_CATEGORIES.keys())
        picked_cat = st.segmented_control(
            "Prompt 分类",
            options=cat_keys,
            default=cat_keys[1],
            label_visibility="collapsed",
            key="cockpit_prompt_cat",
        ) or cat_keys[1]

        for p_item in OLIST_PROMPT_CATEGORIES.get(picked_cat, []):
            if st.button(
                f"▸ {p_item['short']}",
                key=f"cockpit_prompt_{p_item['id']}",
                help=p_item["prompt"],
                use_container_width=True,
            ):
                _execute_cockpit_copilot_question(agent, p_item["prompt"], active_state)
                st.rerun()

        # Bottom Copilot Input Form
        with st.form("cockpit_copilot_input_form", clear_on_submit=True):
            q_in = st.text_input(
                "输入业务问题",
                placeholder=(
                    f"针对 {active_state} 州输入问题，如：分析这里的物流瓶颈..."
                    if active_state != "ALL"
                    else "输入业务问题（支持自然语言查数、归因与诊断）..."
                ),
                label_visibility="collapsed",
            )
            f_c1, f_c2 = st.columns([2.2, 1.4])
            submitted = f_c1.form_submit_button("🚀 发送给 Agent", use_container_width=True)
            if f_c2.form_submit_button("↗️ 完整问数台", use_container_width=True):
                if q_in.strip():
                    st.session_state.prefilled_chat_question = q_in.strip()
                _navigate_to(chat_page)
            if submitted and q_in.strip():
                _execute_cockpit_copilot_question(agent, q_in.strip(), active_state)
                st.rerun()


# =====================================================================
# Page 1: 经营指标驾驶舱（70% 左侧动态画布 + 30% 右侧 AI Copilot）
# =====================================================================
def render_view_cockpit(cfg: WarehouseConfig, agent: DataAgentClient, chat_page: Any, gov_page: Any) -> None:
    db_path = str(cfg.resolve_path(cfg.duckdb_path) or cfg.duckdb_path)
    sem_path = str(cfg.resolve_path(cfg.semantic_dict_path) or cfg.semantic_dict_path)
    evo = EvolutionStore(config=cfg)
    periods_info = get_available_periods(db_path)
    periods: list[str] = periods_info["periods"]
    if not periods:
        st.warning("数仓暂无月度汇总数据，请先执行 dbt build。")
        return

    incomplete_set = set(periods_info["incomplete_periods"])
    default_t = periods_info["default_target"]
    default_b = periods_info["default_base"]

    def _fmt_period(p: str) -> str:
        return f"{p}（残缺月）" if p in incomplete_set else p

    # ---- Unified Shell Top Global Context Header ----
    scope_labels = {
        "all": "全周期汇总",
        "recent_6m": "近 6 个月",
        "month": "当前单月",
    }
    period_scope = st.session_state.cockpit_period_scope
    target_period = st.session_state.get("cockpit_target_period") or (default_t if default_t in periods else periods[0])
    if target_period not in periods:
        target_period = default_t if default_t in periods else periods[0]
    base_candidates = [p for p in periods if p < target_period] or periods
    base_period = default_b if default_b in base_candidates else base_candidates[0]

    geo_df = get_state_geo_overview(db_path, period_scope, target_period)
    state_options = ["ALL"] + (geo_df["state_code"].tolist() if not geo_df.empty else ["SP", "RJ", "MG", "BA"])

    # Consume queued state selection from tile clicks / clear button BEFORE instantiating selectbox
    pending_st = st.session_state.pop("_pending_cockpit_state", None)
    if pending_st is not None and pending_st in state_options:
        st.session_state.cockpit_state_filter = pending_st
        st.session_state["cockpit_state_select_top"] = pending_st

    cur_state = st.session_state.cockpit_state_filter
    if cur_state not in state_options:
        cur_state = "ALL"

    def _fmt_state(code: str) -> str:
        if code == "ALL":
            return "全部 (27州)"
        return f"{code} · {BRAZIL_STATE_NAMES.get(code, code)}"

    if "cockpit_state_select_top" not in st.session_state or st.session_state["cockpit_state_select_top"] not in state_options:
        st.session_state["cockpit_state_select_top"] = cur_state

    with st.container(border=True):
        h_left, h_cfg, h_exp, h_cop = st.columns([3.4, 1.15, 0.95, 1.0])
        with h_left:
            st.markdown(
                f"### 📊 Olist 智能经营驾驶舱  "
                f":blue-badge[📅 {base_period} vs {target_period}] "
                f":gray-badge[范围: {scope_labels[period_scope]}] "
                f":violet-badge[州: {_fmt_state(cur_state)}]"
            )
        with h_cfg:
            with st.popover("⚙️ 账期与筛选", use_container_width=True):
                period_scope = st.selectbox(
                    "时间范围",
                    options=["all", "recent_6m", "month"],
                    index=["all", "recent_6m", "month"].index(st.session_state.cockpit_period_scope),
                    format_func=lambda k: scope_labels[k],
                    key="cockpit_period_scope_sel",
                )
                st.session_state.cockpit_period_scope = period_scope
                target_period = st.selectbox(
                    "锚定账期 (T)",
                    options=periods,
                    index=periods.index(target_period) if target_period in periods else 0,
                    format_func=_fmt_period,
                    key="cockpit_target_period",
                )
                st.selectbox(
                    "州筛选",
                    options=state_options,
                    format_func=_fmt_state,
                    key="cockpit_state_select_top",
                    on_change=_on_top_state_select_change,
                )
        with h_exp:
            trigger_export_modal = st.button("📄 导出简报", key="cockpit_export_brief_btn", use_container_width=True)
        with h_cop:
            cop_lbl = "🤖 收起副驾" if st.session_state.shell_copilot_open else "🤖 唤起副驾"
            if st.button(cop_lbl, key="cockpit_toggle_copilot_btn", use_container_width=True):
                st.session_state.shell_copilot_open = not st.session_state.shell_copilot_open
                st.rerun()

    trigger_late_modal = False
    trigger_decomp_modal = False

    base_candidates = [p for p in periods if p < target_period] or periods
    base_period = default_b if default_b in base_candidates else base_candidates[0]
    active_state = st.session_state.cockpit_state_filter
    geo_df = get_state_geo_overview(db_path, period_scope, target_period)

    # Precompute shared datasets
    kpi_summary = get_dual_pane_kpi_summary(db_path, period_scope, target_period, active_state)
    snapshots_all = get_certified_metrics_snapshot(db_path, sem_path, target_period, base_period)

    # Identify top-risk state for Proactive Alert Bar
    top_risk_row: dict[str, Any] | None = None
    if not geo_df.empty:
        if active_state != "ALL":
            m_df = geo_df[geo_df["state_code"] == active_state]
            if not m_df.empty:
                top_risk_row = m_df.iloc[0].to_dict()
        else:
            big_states = geo_df[geo_df["delivered_orders"] >= 500]
            cand_df = big_states if not big_states.empty else geo_df
            top_risk_row = cand_df.sort_values("late_delivery_rate_pct", ascending=False).iloc[0].to_dict()

    # ---- Main 68% Left Dynamic Canvas + 32% Right Collapsible Copilot Split ----
    if st.session_state.shell_copilot_open:
        left_canvas, right_copilot = st.columns([68, 32], gap="medium")
    else:
        left_canvas = st.container()
        right_copilot = None

    with left_canvas:
        cards = get_cockpit_kpi_cards(db_path, target_period, base_period)
        cards_map = {c["metric_name"]: c for c in cards}
        gmv_c = cards_map.get("delivered_gmv") or {}
        ord_c = cards_map.get("delivered_orders_count") or {}
        aov_c = cards_map.get("avg_order_value") or {}
        ot_c = cards_map.get("on_time_delivery_rate") or {}
        perf_c = cards_map.get("perfect_order_rate") or {}
        risk_c = cards_map.get("seller_high_risk_rate") or {}

        # 1. Proactive Executive Summary Bar (老板视角 3 秒焦点简报)
        with st.container(border=True):
            al_left, al_b1, al_b2 = st.columns([3.7, 1.5, 1.0])
            gmv_val_s = gmv_c.get("value_str", kpi_summary["gmv_str"])
            gmv_del_s = gmv_c.get("delta_str", "")
            ot_val_s = ot_c.get("value_str", f"{kpi_summary['on_time_rate_pct']:.1f}%")
            ot_del_s = ot_c.get("delta_str", "")
            state_note = (
                f"；重点关注 **{top_risk_row['state_name']} ({top_risk_row['state_code']})** 延迟率 {top_risk_row['late_delivery_rate_pct']:.1f}%"
                if top_risk_row
                else ""
            )
            al_left.markdown(
                f"📌 **本期经营焦点（{target_period} vs {base_period}）**：实际签收成交额 **{gmv_val_s}**（`{gmv_del_s}`）；"
                f"需重点干预的风险点是 **【履约准时送达率 {ot_del_s}】** 至 **{ot_val_s}**{state_note}。"
            )
            if al_b1.button("⚡ 一键诊断履约下滑原因", key="cockpit_alert_agent_btn", use_container_width=True):
                st.session_state.shell_copilot_open = True
                focus_st = active_state if active_state != "ALL" else (top_risk_row["state_code"] if top_risk_row else "RJ")
                _set_cockpit_state(focus_st)
                _execute_cockpit_copilot_question(
                    agent,
                    f"请诊断 {target_period} 履约准时送达率（on_time_delivery_rate）变化原因，并重点拆解 {focus_st} 州延迟交付与 1 星差评关系",
                    focus_st,
                )
                st.rerun()
            if al_b2.button("📋 延迟订单", key="cockpit_alert_late_btn", use_container_width=True):
                trigger_late_modal = True

        # 2. Causal Pyramid Layer 1: Full-Width North-Star Banner Card
        with st.container(border=True):
            ns_l, ns_r = st.columns([2.4, 2.2], gap="medium", vertical_alignment="center")
            with ns_l:
                gmv_snap = snapshots_all.get("delivered_gmv") or {}
                st.metric(
                    label=gmv_c.get("title", "实际签收成交额"),
                    value=gmv_val_s,
                    delta=gmv_del_s,
                    delta_color=gmv_c.get("delta_color", "normal"),
                    chart_data=gmv_c.get("sparkline"),
                    chart_type="line",
                    help=gmv_snap.get("ai_hint") or "已签收订单成交总额，剔除取消单",
                )
            with ns_r:
                act_row1, act_row2 = st.columns(2)
                if act_row1.button("✨ AI 异动归因", key="cockpit_attr_delivered_gmv", use_container_width=True):
                    st.session_state.pending_attribution_req = {
                        "metric_name": "delivered_gmv",
                        "baseline_period": base_period,
                        "target_period": target_period,
                        "top_k": 5,
                    }
                    _navigate_to(chat_page)
                if act_row2.button("🌳 指标分解树", key="cockpit_open_decomp_tree_btn", use_container_width=True):
                    trigger_decomp_modal = True

        # 3. Causal Pyramid Layer 2: Symmetrical 2-Column Driver Chains
        pyr_l, pyr_r = st.columns(2, gap="large")

        with pyr_l:
            with st.container(border=True):
                st.markdown("#### 📈 增长引擎：量 × 价拆解", help="实际签收成交额 = 已履约订单量 × 已履约客单价")
                g1, g2 = st.columns(2)
                with g1:
                    st.metric(
                        label=ord_c.get("title", "已履约订单量"),
                        value=ord_c.get("value_str", f"{kpi_summary['valid_orders']:,}"),
                        delta=ord_c.get("delta_str", ""),
                        delta_color=ord_c.get("delta_color", "normal"),
                        chart_data=ord_c.get("sparkline"),
                        chart_type="line",
                    )
                with g2:
                    st.metric(
                        label=aov_c.get("title", "已履约客单价"),
                        value=aov_c.get("value_str", "-"),
                        delta=aov_c.get("delta_str", ""),
                        delta_color=aov_c.get("delta_color", "normal"),
                        chart_data=aov_c.get("sparkline"),
                        chart_type="line",
                    )
                st.markdown(f"客户复购率 **{kpi_summary['repeat_rate_pct']:.2f}%** · {kpi_summary['repeat_customers']:,} 位复购客户")

        with pyr_r:
            with st.container(border=True):
                st.markdown("#### 🛡️ 履约与风控健康度", help="监控履约时效、完美订单率与商户授信风险")
                h1, h2, h3 = st.columns(3)
                with h1:
                    st.metric(
                        label=f"{ot_c.get('title', '准时送达率')} 🚨",
                        value=ot_val_s,
                        delta=ot_del_s,
                        delta_color=ot_c.get("delta_color", "normal"),
                    )
                with h2:
                    st.metric(
                        label=perf_c.get("title", "完美订单率"),
                        value=perf_c.get("value_str", "-"),
                        delta=perf_c.get("delta_str", ""),
                        delta_color=perf_c.get("delta_color", "normal"),
                    )
                with h3:
                    st.metric(
                        label=f"{risk_c.get('title', '高风险商户占比')} ⚠️",
                        value=risk_c.get("value_str", "-"),
                        delta=risk_c.get("delta_str", ""),
                        delta_color=risk_c.get("delta_color", "inverse"),
                    )

                risk_b1, risk_b2 = st.columns(2)
                if risk_b1.button("⚡ 排查准时率下滑", key="cockpit_attr_on_time_delivery_rate", use_container_width=True):
                    st.session_state.pending_attribution_req = {
                        "metric_name": "on_time_delivery_rate",
                        "baseline_period": base_period,
                        "target_period": target_period,
                        "top_k": 5,
                    }
                    _navigate_to(chat_page)
                if risk_b2.button("💬 追问高风险商户", key="cockpit_ask_seller_high_risk_rate", use_container_width=True):
                    risk_snap = snapshots_all.get("seller_high_risk_rate") or {}
                    evolved_risk = evo.get_metric_starter_questions(
                        "seller_high_risk_rate",
                        base_table=str(risk_snap.get("base_table") or ""),
                        display_name="高风险授信商户占比",
                        static_questions=[risk_c.get("starter_question", ""), *(risk_snap.get("starter_questions") or [])],
                        limit=3,
                    )
                    st.session_state.prefilled_chat_question = (
                        evolved_risk[0]["question"]
                        if evolved_risk
                        else risk_c.get("starter_question", f"{target_period} 高风险授信商户主要集中在哪些州和类目？")
                    )
                    _navigate_to(chat_page)

        # 4. Core 2x2 Business Analysis Grid (State Geo / Delay Cliff / Payment / Pinned Agent Canvas)
        row1_l, row1_r = st.columns(2)

        # 3.1 Brazil States Revenue & Freight Ratio (Dual-Metric Combo Chart with Click-to-Select)
        with row1_l:
            with st.container(border=True):
                st.markdown(
                    "**🗺️ 巴西各州营收与运费占比**",
                    help="点击图中任意州柱子即可联动全盘，并在右侧智能副驾锁定该州上下文",
                )
                if not geo_df.empty:
                    top_geo = geo_df.head(8).iloc[::-1].copy()
                    fig_geo = go.Figure()
                    fig_geo.add_trace(
                        go.Bar(
                            name="成交额 (GMV)",
                            y=top_geo["state_code"],
                            x=top_geo["delivered_gmv"],
                            orientation="h",
                            xaxis="x",
                            marker_color=[
                                "#1D4ED8" if sc == active_state else "#3B82F6"
                                for sc in top_geo["state_code"]
                            ],
                            customdata=top_geo[["state_name", "late_delivery_rate_pct", "freight_ratio_pct"]],
                            hovertemplate="<b>%{y} · %{customdata[0]}</b><br>成交额: R$ %{x:,.0f}<br>运费占比: %{customdata[2]:.1f}%<br>延迟率: %{customdata[1]:.1f}%<extra></extra>",
                        )
                    )
                    fig_geo.add_trace(
                        go.Scatter(
                            name="运费占比 (%)",
                            y=top_geo["state_code"],
                            x=top_geo["freight_ratio_pct"],
                            xaxis="x2",
                            mode="lines+markers",
                            line=dict(color="#F59E0B", width=2.2),
                            marker=dict(size=7, color="#F59E0B"),
                            hovertemplate="<b>%{y}</b><br>运费占比: %{x:.1f}%<extra></extra>",
                        )
                    )
                    fig_geo.update_layout(
                        height=320,
                        margin=dict(l=8, r=12, t=32, b=10),
                        xaxis=dict(title="成交额 (BRL)"),
                        xaxis2=dict(
                            title="运费占比 (%)",
                            overlaying="x",
                            side="top",
                            showgrid=False,
                        ),
                        yaxis=dict(title=""),
                        legend=dict(orientation="h", yanchor="bottom", y=1.14, xanchor="right", x=1),
                    )
                    geo_evt = st.plotly_chart(
                        fig_geo,
                        use_container_width=True,
                        on_select="rerun",
                        selection_mode=("points",),
                        key="cockpit_geo_combo_chart",
                    )
                    sel_pts = (getattr(geo_evt, "selection", None) or {}).get("points") or []
                    if sel_pts:
                        clicked_state = str(sel_pts[0].get("y") or "")
                        if clicked_state and clicked_state in state_options and clicked_state != active_state:
                            _set_cockpit_state(clicked_state)
                            st.rerun()

        # 3.2 Delivery Delay Days vs Review Score (Dual-Axis Cliff Curve)
        with row1_r:
            with st.container(border=True):
                st.markdown("**📉 交付延迟与评分关系**", help="延迟超过 3 天后客户评分出现明显断崖下跌")
                delay_df = get_delay_vs_score_curve(db_path, period_scope, target_period, active_state)
                if not delay_df.empty:
                    fig_d = go.Figure()
                    fig_d.add_trace(
                        go.Bar(
                            name="订单量",
                            x=delay_df["delay_bucket"],
                            y=delay_df["order_count"],
                            yaxis="y",
                            marker_color=[
                                "rgba(244,63,94,0.35)" if idx >= 4 else "rgba(59,130,246,0.28)"
                                for idx in range(len(delay_df))
                            ],
                        )
                    )
                    fig_d.add_trace(
                        go.Scatter(
                            name="平均评分",
                            x=delay_df["delay_bucket"],
                            y=delay_df["avg_score"],
                            yaxis="y2",
                            mode="lines+markers",
                            line=dict(color="#e11d48", width=2.5),
                            marker=dict(size=7),
                        )
                    )
                    fig_d.update_layout(
                        height=320,
                        margin=dict(l=10, r=10, t=15, b=10),
                        yaxis=dict(title="订单量"),
                        yaxis2=dict(title="平均评分", overlaying="y", side="right", range=[1, 5]),
                        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
                    )
                    st.plotly_chart(fig_d, use_container_width=True)

        row2_l, row2_r = st.columns(2)

        # 3.3 Payment Methods & Credit Card 1-10 Installments AOV
        with row2_l:
            with st.container(border=True):
                ph1, ph2 = st.columns([2.2, 1.6])
                ph1.markdown("**💳 支付方式与信用卡分期分布**")
                pay_tab = ph2.segmented_control(
                    "支付视图",
                    options=["share", "installments"],
                    default=st.session_state.cockpit_pay_tab,
                    format_func=lambda t: "支付占比" if t == "share" else "1-10期客单价",
                    label_visibility="collapsed",
                    key="cockpit_pay_tab_seg",
                ) or "share"
                st.session_state.cockpit_pay_tab = pay_tab
                pay_stats = get_payment_and_installment_stats(db_path, period_scope, target_period, active_state)

                if pay_tab == "share" and not pay_stats["share"].empty:
                    fig_p = px.pie(
                        pay_stats["share"],
                        names="payment_type",
                        values="orders",
                        hole=0.52,
                        hover_data=["share_pct", "avg_order_value"],
                    )
                    fig_p.update_layout(height=260, margin=dict(l=6, r=6, t=10, b=10))
                    st.plotly_chart(fig_p, use_container_width=True)
                elif not pay_stats["installments"].empty:
                    fig_i = px.bar(
                        pay_stats["installments"],
                        x="installments",
                        y="avg_order_value",
                        hover_data=["orders"],
                        labels={"installments": "信用卡分期期数", "avg_order_value": "平均客单价 (BRL)"},
                    )
                    fig_i.update_layout(height=260, margin=dict(l=6, r=6, t=10, b=10))
                    st.plotly_chart(fig_i, use_container_width=True)

        # 3.4 Dynamic Extension Slot / Pinned Agent Charts
        with row2_r:
            with st.container(border=True):
                pinned = st.session_state.pinned_dashboard_charts
                st.markdown(f"**📌 动态扩展位 · Agent 推送画布** :green-badge[已固定 {len(pinned)} 张]")
                if not pinned:
                    st.info("在右侧 Olist Data Agent 对话流中点击任意图表右上角的 **「📌 固定到画布」**，图表将无缝插入此处。")
                else:
                    p_ids = [p["id"] for p in pinned]
                    if st.session_state.active_pinned_chart_id not in p_ids:
                        st.session_state.active_pinned_chart_id = p_ids[-1]

                    sel_pid = st.selectbox(
                        "切换已固定图表",
                        options=p_ids,
                        index=p_ids.index(st.session_state.active_pinned_chart_id),
                        format_func=lambda pid: next((p["title"] for p in pinned if p["id"] == pid), pid),
                        label_visibility="collapsed",
                        key="pinned_chart_selector",
                    )
                    st.session_state.active_pinned_chart_id = sel_pid
                    cur_pin = next(p for p in pinned if p["id"] == sel_pid)
                    render_mini_plotly_from_rows(cur_pin["rows"], title=cur_pin["title"], height=215)
                    st.caption(f"AI 结论：{cur_pin['note']}")
                    if st.button("🗑️ 从画布移出当前图表", key=f"unpin_btn_{sel_pid}"):
                        st.session_state.pinned_dashboard_charts = [p for p in pinned if p["id"] != sel_pid]
                        st.session_state.active_pinned_chart_id = None
                        st.rerun()

    if right_copilot is not None:
        with right_copilot:
            _render_inline_copilot_panel(cfg, agent, active_state, chat_page, gov_page)

    # Trigger modal ONLY on the click rerun (prevents ghost re-opening after user closes via X/backdrop)
    if trigger_decomp_modal:
        render_decomp_tree_dialog(db_path, sem_path, target_period, base_period, chat_page, _navigate_to, agent)
    elif trigger_late_modal:
        _render_late_orders_dialog(db_path, period_scope, target_period, active_state)
    elif trigger_export_modal:
        md_report = build_executive_markdown_report(
            scope_label=_fmt_state(active_state),
            period_label=f"{scope_labels[period_scope]} (锚定 {target_period})",
            kpi=kpi_summary,
            top_risk_state=top_risk_row,
        )
        _render_export_report_dialog(md_report)


@st.fragment
def _render_attribution_panel_fragment(
    agent: DataAgentClient,
    metric_names: list[str],
    metric_label_map: dict[str, str],
    periods: list[str],
    default_t: str,
    default_b: str,
) -> None:
    """Isolated fragment for multi-dimensional attribution with compact st.popover parameter bar."""
    cur_metric = st.session_state.get("quick_attr_metric") or (metric_names[0] if metric_names else "delivered_gmv")
    cur_tgt = st.session_state.get("quick_attr_tgt") or default_t
    cur_base = st.session_state.get("quick_attr_base") or default_b
    cur_topk = int(st.session_state.get("quick_attr_topk") or 5)

    with st.container(border=True):
        bar_l, bar_cfg, bar_run = st.columns([3.6, 1.3, 1.1])
        bar_l.markdown(
            f"**⚡ 多维异动归因**  "
            f":blue-badge[指标: {metric_label_map.get(cur_metric, cur_metric)}] "
            f":gray-badge[对比期: {cur_base} → {cur_tgt}] "
            f":violet-badge[Top {cur_topk}]"
        )
        with bar_cfg:
            with st.popover("⚙️ 归因参数配置", use_container_width=True):
                chosen_metric = st.selectbox(
                    "选择官方认证指标",
                    options=metric_names or ["delivered_gmv"],
                    format_func=lambda k: metric_label_map.get(k, k),
                    key="quick_attr_metric",
                )
                tgt_period = st.selectbox(
                    "目标期 (T)",
                    options=periods,
                    index=periods.index(default_t) if default_t in periods else 0,
                    key="quick_attr_tgt",
                )
                base_opts = [p for p in periods if p < tgt_period] or periods
                base_period = st.selectbox(
                    "基期 (T-1)",
                    options=base_opts,
                    index=base_opts.index(default_b) if default_b in base_opts else 0,
                    key="quick_attr_base",
                )
                top_k = st.number_input("Top K", min_value=3, max_value=15, value=5, key="quick_attr_topk")
        with bar_run:
            if st.button("⚡ 运行异动归因", key="run_quick_attr", use_container_width=True):
                with st.spinner("正在执行多维归因拆解..."):
                    st.session_state.last_quick_attribution = agent.mcp.run_attribution(
                        metric_name=chosen_metric,
                        baseline_period=base_period,
                        target_period=tgt_period,
                        top_k=int(top_k),
                    )
                    st.session_state.shell_locked_metric = chosen_metric

    if st.session_state.last_quick_attribution is not None:
        render_attribution_charts(st.session_state.last_quick_attribution)


def _render_trust_badge_bar(
    summary: dict[str, Any],
    *,
    key_prefix: str,
    gov_page: Any,
    is_ast_drilldown: bool = False,
) -> None:
    """Render a compact one-line trust & transparency badge bar with direct lineage jump."""
    b_col, lin_col = st.columns([5.2, 1.0])
    with b_col:
        parts: list[str] = []
        if summary.get("guardrail_passed"):
            parts.append(":green-badge[✓ 口径已校验]")
        else:
            parts.append(":red-badge[✗ 校验未通过]")
        if is_ast_drilldown:
            parts.append(":violet-badge[⚡ 快捷下钻]")
        aggs = summary.get("aggregations") or []
        agg_txt = ", ".join(aggs[:3]) if aggs else "明细"
        parts.append(f":gray-badge[汇总: {agg_txt}]")
        st.markdown(" ".join(parts))
    with lin_col:
        tables = summary.get("tables") or []
        if tables and st.button("🕸️ 血缘溯源", key=f"chat_lin_{key_prefix}", use_container_width=True):
            _jump_to_lineage(tables[0], gov_page)


@st.fragment
def _render_chat_history_fragment(
    cfg: WarehouseConfig,
    db_path: str,
    certified_metrics: list[dict[str, Any]],
    gov_page: Any,
) -> None:
    """Isolated fragment for chat turns and zero-hallucination AST drill-down capsules."""
    qbank = QuestionBank(bank_path=ROOT_DIR / "eval" / "custom_questions.json", duckdb_path=cfg.duckdb_path, config=cfg)

    for idx, turn in enumerate(st.session_state.chat_history):
        with st.chat_message("user"):
            st.write(turn["question"])
        with st.chat_message("assistant"):
            sql_text = turn.get("sql") or ""
            summary: dict[str, Any] | None = None
            if sql_text:
                summary = extract_sql_trust_summary(sql_text, config=cfg)
                _render_trust_badge_bar(
                    summary,
                    key_prefix=f"turn_{idx}",
                    gov_page=gov_page,
                    is_ast_drilldown=bool(turn.get("is_ast_drilldown")),
                )

            st.write(turn.get("answer", ""))

            if turn.get("rows"):
                df_res = pd.DataFrame(turn["rows"])
                st.dataframe(df_res, use_container_width=True)
                if len(df_res.columns) >= 2 and len(df_res) > 1:
                    num_cols = df_res.select_dtypes(include="number").columns.tolist()
                    if num_cols:
                        fig = px.bar(df_res, x=df_res.columns[0], y=num_cols[0], title=f"{num_cols[0]} 分布")
                        st.plotly_chart(fig, use_container_width=True)

            # ---- Phase 2: sqlglot AST 零幻觉快捷下钻胶囊 ----
            if sql_text and turn.get("status") == "ok" and summary is not None:
                legal_dims = get_legal_drilldown_dimensions(sql_text, certified_metrics, config=cfg)
                if summary["can_ast_drilldown"] and legal_dims:
                    st.markdown("**快捷下钻**")
                    dim_slice = legal_dims[:5]
                    d_cols = st.columns(len(dim_slice))
                    allowed_set = {d["column"] for d in legal_dims}
                    for d_idx, dim_info in enumerate(dim_slice):
                        col_name = dim_info["column"]
                        label = dim_info["label"]
                        if d_cols[d_idx].button(
                            f"⚡ 按 {label} 下钻",
                            key=f"ast_drill_{idx}_{col_name}",
                            use_container_width=True,
                        ):
                            rewritten = rewrite_sql_for_drilldown(
                                sql_text,
                                col_name,
                                config=cfg,
                                limit=20,
                                allowed_dimensions=allowed_set,
                            )
                            if rewritten.get("status") == "ok":
                                try:
                                    drill_df = query_df(db_path, rewritten["rewritten_sql"])
                                    turn["ast_drilldown_result"] = {
                                        "dimension": col_name,
                                        "dimension_label": label,
                                        "sql": rewritten["rewritten_sql"],
                                        "trust_summary": rewritten["trust_summary"],
                                        "rows": drill_df.to_dict(orient="records"),
                                        "row_count": len(drill_df),
                                        "error": None,
                                    }
                                except Exception as exc:
                                    turn["ast_drilldown_result"] = {
                                        "dimension": col_name,
                                        "dimension_label": label,
                                        "sql": rewritten["rewritten_sql"],
                                        "error": f"下钻执行失败（可改用大模型追问）：{exc}",
                                    }
                            else:
                                turn["ast_drilldown_result"] = {
                                    "dimension": col_name,
                                    "dimension_label": label,
                                    "fallback_reason": rewritten.get("reason") or rewritten.get("error"),
                                }
                elif not summary["can_ast_drilldown"] and legal_dims:
                    st.caption(f"ℹ️ {summary.get('fallback_reason') or '复杂查询已自动启用大模型下钻回退。'}")
                    if st.button(
                        f"🤖 回退大模型按 {legal_dims[0]['label']} 下钻",
                        key=f"llm_fallback_drill_{idx}",
                    ):
                        st.session_state.prefilled_chat_question = (
                            f"基于上一轮问题「{turn['question']}」，请按 {legal_dims[0]['label']}({legal_dims[0]['column']}) 进一步下钻拆解"
                        )
                        st.rerun()

                # Render inline AST drill-down result right inside this fragment
                drill_res = turn.get("ast_drilldown_result")
                if drill_res:
                    with st.container(border=True):
                        st.markdown(f"**⚡ 下钻切片 · 按{drill_res['dimension_label']}**")
                        if drill_res.get("error"):
                            st.warning(drill_res["error"])
                        elif drill_res.get("fallback_reason"):
                            st.info(drill_res["fallback_reason"])
                        else:
                            if drill_res.get("trust_summary"):
                                _render_trust_badge_bar(
                                    drill_res["trust_summary"],
                                    key_prefix=f"turn_{idx}_drill_{drill_res['dimension']}",
                                    gov_page=gov_page,
                                    is_ast_drilldown=True,
                                )
                            d_rows = drill_res.get("rows") or []
                            if d_rows:
                                df_drill = pd.DataFrame(d_rows)
                                num_cols = df_drill.select_dtypes(include="number").columns.tolist()
                                if len(df_drill.columns) >= 2 and num_cols:
                                    fig_d = px.bar(
                                        df_drill,
                                        x=df_drill.columns[0],
                                        y=num_cols[0],
                                        title=f"按 {drill_res['dimension_label']} 下钻：{num_cols[0]} Top {len(df_drill)}",
                                    )
                                    st.plotly_chart(fig_d, use_container_width=True)
                                st.dataframe(df_drill, use_container_width=True, hide_index=True)
                            else:
                                st.info("下钻切片返回 0 行结果。")
                            with st.expander("查看 AST 改写后的下钻 SQL", expanded=False):
                                st.code(drill_res.get("sql", ""), language="sql")

            if turn.get("attribution"):
                render_attribution_charts(turn["attribution"])

            with st.expander("ℹ️ 数据口径与算法校验", expanded=False):
                if sql_text:
                    st.code(sql_text, language="sql")
                st.write(f"执行次数：`{turn.get('attempts_used', 0)}` | 底层表：`{turn.get('tables_recalled', [])}`")
                if turn.get("retry_trace"):
                    st.json(turn["retry_trace"])

            if sql_text and turn.get("status") == "ok":
                act_c1, act_c2 = st.columns([1.2, 1.5])
                with act_c1:
                    if st.button("⭐ 沉淀至自进化记忆", key=f"chat_promote_{idx}", use_container_width=True):
                        try:
                            evo_store = EvolutionStore(config=cfg)
                            tags = list(turn.get("tables_recalled") or [])
                            evo_store.promote_few_shot(
                                turn["question"],
                                sql_text,
                                score=0.95,
                                tags=tags,
                                config=cfg,
                            )
                            st.success("已沉淀至自进化记忆并同步反哺驾驶舱推荐追问！")
                        except EvolutionValidationError as exc:
                            st.warning(f"沉淀未通过校验：{exc}")
                with act_c2:
                    with st.popover("📌 一键转入测试题库", use_container_width=True):
                        stage = st.selectbox(
                            "业务过程",
                            ["招商转化", "分期支付", "跨州履约", "售后评价", "商户授信预警", "通用"],
                            key=f"qb_stage_{idx}",
                        )
                        qtype = st.selectbox(
                            "题型",
                            ["回归保护", "口径反问", "防膨胀连表", "同环比时间计算", "异动归因", "血缘排查"],
                            key=f"qb_type_{idx}",
                        )
                        verdict = st.radio(
                            "标注结果",
                            ["正确（存入回归保护）", "有误（存入待修错题）"],
                            key=f"qb_verdict_{idx}",
                        )
                        corrected_sql = ""
                        if verdict.startswith("有误"):
                            corrected_sql = st.text_area("可选：输入修正后的参考 SQL", key=f"qb_fixsql_{idx}")
                        if st.button("确认写入题库", key=f"qb_save_{idx}"):
                            try:
                                saved = qbank.save_from_conversation(
                                    turn["question"],
                                    is_correct=verdict.startswith("正确"),
                                    generated_sql=sql_text,
                                    corrected_sql=corrected_sql or None,
                                    business_stage=stage,
                                    question_type=qtype,
                                    expected_tables=turn.get("tables_recalled") or [],
                                )
                                st.success(f"已写入题库：`{saved['id']}`（状态：{saved['status']}）")
                            except QuestionVerificationError as exc:
                                st.error(f"写入失败（DuckDB 校验未通过）：{exc}")


# =====================================================================
# Page 2: 智能问数与多维归因（Unified Shell: 顶部上下文栏 + 异动雷达条 + 归因卡片）
# =====================================================================
def render_view_chat(cfg: WarehouseConfig, agent: DataAgentClient, is_live_llm: bool, gov_page: Any) -> None:
    db_path = str(cfg.resolve_path(cfg.duckdb_path) or cfg.duckdb_path)
    sem_path = str(cfg.resolve_path(cfg.semantic_dict_path) or cfg.semantic_dict_path)
    periods_info = get_available_periods(db_path)
    periods: list[str] = periods_info["periods"] or ["2026-09", "2026-08"]
    default_t = periods_info.get("default_target") or periods[0]
    default_b = periods_info.get("default_base") or periods[-1]

    # Unified Shell Compact Header (Engine status moved to sidebar expander to eliminate top noise)
    with st.container(border=True):
        ch_l, ch_r = st.columns([4.8, 1.2])
        ch_l.markdown(
            f"### 🔍 智能问数与多维异动归因  "
            f":blue-badge[📅 当前对比账期：{default_b} vs {default_t}]"
        )
        with ch_r:
            if st.button("🕸️ 血缘拓扑", key="chat_header_gov_btn", use_container_width=True):
                _navigate_to(gov_page)

    # Auto-run attribution if jumped from Cockpit
    if st.session_state.pending_attribution_req is not None:
        req = st.session_state.pending_attribution_req
        st.session_state.pending_attribution_req = None
        with st.spinner(f"正在从驾驶舱触发归因：{req['metric_name']} ({req['baseline_period']} -> {req['target_period']})..."):
            st.session_state.last_quick_attribution = agent.mcp.run_attribution(**req)

    # Compact Horizontal 3-Card Proactive Anomaly Radar Strip (click to refresh attribution)
    alerts = get_anomaly_radar(db_path, sem_path, default_t, default_b)
    if alerts:
        r_cols = st.columns(min(3, len(alerts)))
        for idx_a, alert in enumerate(alerts[:3]):
            icon = "🚨" if alert["is_deterioration"] else "📈"
            with r_cols[idx_a]:
                with st.container(border=True):
                    st.caption(f"{icon} {alert['domain']} · {alert['display_name']}")
                    st.markdown(f"**{alert['value_str']}** ｜ `{alert['delta_str']}`")
                    if st.button("⚡ 一键归因", key=f"chat_radar_attr_{alert['name']}_{idx_a}", use_container_width=True):
                        with st.spinner(f"正在归因 {alert['display_name']}..."):
                            st.session_state.last_quick_attribution = agent.mcp.run_attribution(
                                metric_name=alert["name"],
                                baseline_period=default_b,
                                target_period=default_t,
                                top_k=5,
                            )
                        st.rerun()

    store = MetricsStore(cfg)
    certified_metrics = store.list_metrics(tier="certified")
    if not certified_metrics:
        certified_metrics = store.list_metrics()
    metric_label_map = {
        m["name"]: f"{m.get('display_name') or m['name']} ({m.get('domain', '通用')})"
        for m in certified_metrics
        if m.get("name")
    }
    metric_names = list(metric_label_map.keys())

    _render_attribution_panel_fragment(agent, metric_names, metric_label_map, periods, default_t, default_b)

    st.caption("💡 **快捷提问胶囊（点击即查数）：**")
    q_cols = st.columns(4)
    sample_prompts = [
        "查看最近几个月成交额趋势",
        "各州干线物流延误率对比是多少",
        "商户授信风险等级分布",
        "客户复购率是多少？",
    ]
    triggered_sample: str | None = st.session_state.prefilled_chat_question
    st.session_state.prefilled_chat_question = None
    for idx, sample in enumerate(sample_prompts):
        if q_cols[idx].button(sample, key=f"sample_q_{idx}", use_container_width=True):
            triggered_sample = sample

    _render_chat_history_fragment(cfg, db_path, certified_metrics, gov_page)

    if st.session_state.pending_disambiguation is not None:
        disamb: DisambiguationResult = st.session_state.pending_disambiguation
        st.warning(f"检测到多口径歧义（{disamb.ambiguous_term}）：{disamb.clarification_question}")
        opt_labels = [f"[{opt.index}] {opt.display_name}（{opt.caliber}）— {opt.description}" for opt in disamb.options]
        chosen_idx = st.radio("请选择统计口径：", range(len(opt_labels)), format_func=lambda i: opt_labels[i], key="disamb_choice")
        remember_term = st.checkbox("记住该术语口径到自进化记忆（下次自动识别）", value=True, key="disamb_remember")
        if st.button("确认口径并执行查询", key="disamb_confirm"):
            selected_opt = disamb.options[chosen_idx]
            try:
                res = agent.ask(
                    st.session_state.pending_question,
                    pending_disambiguation=disamb,
                    clarification_reply=str(selected_opt.index),
                    remember_term=remember_term,
                )
                st.session_state.pending_disambiguation = None
                st.session_state.pending_question = None
                st.session_state.chat_history.append(res.to_dict())
                st.rerun()
            except Exception as exc:
                st.error(f"查询失败：{redact_secrets(str(exc), [agent.llm_config.api_key])}")

    user_input = st.chat_input("输入业务问题（支持自然语言查数、口径消歧、多维归因）...")
    prompt = triggered_sample or user_input
    if prompt:
        try:
            res = agent.ask(prompt)
            if res.status == "needs_clarification" and res.disambiguation is not None:
                st.session_state.pending_disambiguation = res.disambiguation
                st.session_state.pending_question = prompt
            else:
                st.session_state.pending_disambiguation = None
                st.session_state.pending_question = None
                st.session_state.chat_history.append(res.to_dict())
            st.rerun()
        except Exception as exc:
            st.error(f"请求失败：{redact_secrets(str(exc), [agent.llm_config.api_key])}")


# =====================================================================
# Page 3: 血缘拓扑与质量巡检
# =====================================================================
def render_view_governance(cfg: WarehouseConfig, agent: DataAgentClient) -> None:
    with st.container(border=True):
        st.markdown("### 🕸️ 分层血缘拓扑与 dbt 质量巡检  :blue-badge[raw → staging → intermediate → marts → metric]")

    tab_lineage, tab_quality = st.tabs(["可视化血缘拓扑 (Mermaid DAG)", "dbt 质量巡检报告 (Quality)"])

    with tab_lineage:
        lineage_p = cfg.resolve_path(cfg.lineage_path) or Path(cfg.lineage_path)
        lineage = _load_json_file(lineage_p)
        nodes = lineage.get("nodes") or {}
        node_ids = sorted(nodes.keys()) if isinstance(nodes, dict) else [n.get("id", "") for n in nodes]
        raw_edges = lineage.get("edges") or []

        # Phase 2: Handle bidirectional lineage jump from Cockpit / Chat
        focus_req = st.session_state.lineage_focus_target
        if focus_req:
            st.session_state.lineage_focus_target = None
            matched_node = None
            if focus_req in node_ids:
                matched_node = focus_req
            elif f"metric.{focus_req}" in node_ids:
                matched_node = f"metric.{focus_req}"
            else:
                bare = focus_req.split(".")[-1].lower()
                matched_node = next((nid for nid in node_ids if nid.lower().endswith(f".{bare}") or nid.lower() == bare), None)
            if matched_node:
                st.session_state["lin_target"] = matched_node

        if st.session_state.lineage_focus_banner:
            st.info(f"已直达血缘溯源节点：**`{st.session_state.lineage_focus_banner}`**（高亮蓝框为当前定位节点）")
            st.session_state.lineage_focus_banner = None

        c1, c2, c3 = st.columns([3, 1, 1])
        default_node_idx = node_ids.index("marts.fct_orders") if "marts.fct_orders" in node_ids else 0
        target = c1.selectbox("选择表 / 模型 / 指标节点", node_ids or ["marts.fct_orders"], index=default_node_idx, key="lin_target")
        direction = c2.selectbox("追踪方向", ["both", "upstream", "downstream"], key="lin_dir")
        max_depth = c3.slider("最大深度", 1, 8, 4, key="lin_depth")

        if target:
            impact = agent.mcp.analyze_lineage_impact(target=target, direction=direction, max_depth=max_depth)
            m1, m2, m3 = st.columns(3)
            m1.metric("匹配起点", len(impact.get("matched_seeds") or []))
            m2.metric("上游依赖节点数", len(impact.get("upstream_nodes") or []))
            m3.metric("下游影响节点数", len(impact.get("downstream_nodes") or []))

            st.subheader("上下游分层血缘图谱")
            lin_mode = st.radio(
                "血缘图谱交互模式",
                ["可点击分层 DAG (React Flow)", "Mermaid 静态分层图"],
                horizontal=True,
                key="lineage_graph_mode",
            )
            if lin_mode == "可点击分层 DAG (React Flow)":
                try:
                    from streamlit_flow import StreamlitFlowEdge, StreamlitFlowNode, StreamlitFlowState, streamlit_flow
                    from streamlit_flow.layouts import LayeredLayout

                    imp_edges = (impact.get("upstream_edges") or []) + (impact.get("downstream_edges") or [])
                    vis_nodes = {target}
                    for e in imp_edges[:36]:
                        s_n = str(e.get("source") or e.get("source_table") or "")
                        t_n = str(e.get("target") or "")
                        if s_n:
                            vis_nodes.add(s_n)
                        if t_n:
                            vis_nodes.add(t_n)
                    f_nodes = [
                        StreamlitFlowNode(
                            id=nid,
                            pos=(idx * 220, 0),
                            data={"content": f"**{nid}**"},
                            node_type="default",
                            style={
                                "backgroundColor": "#DBEAFE" if nid == target else "#FFFFFF",
                                "border": "2px solid #2563EB" if nid == target else "1px solid #94A3B8",
                                "borderRadius": "8px",
                                "padding": "6px 10px",
                                "fontSize": "11px",
                                "width": 210,
                            },
                        )
                        for idx, nid in enumerate(sorted(vis_nodes))
                    ]
                    f_edges = [
                        StreamlitFlowEdge(
                            id=f"le::{i}::{e.get('source') or e.get('source_table')}->{e.get('target')}",
                            source=str(e.get("source") or e.get("source_table")),
                            target=str(e.get("target")),
                            label=str(e.get("relationship") or ""),
                        )
                        for i, e in enumerate(imp_edges[:36])
                        if (e.get("source") or e.get("source_table")) and e.get("target")
                    ]
                    l_state_key = f"flow_lineage_{target}_{direction}_{max_depth}"
                    if l_state_key not in st.session_state:
                        st.session_state[l_state_key] = StreamlitFlowState(nodes=f_nodes, edges=f_edges)
                    upd_l = streamlit_flow(
                        key=f"flow_lineage_canvas_{target}",
                        state=st.session_state[l_state_key],
                        layout=LayeredLayout(direction="right"),
                        fit_view=True,
                        height=340,
                        get_node_on_click=True,
                        show_controls=True,
                    )
                    st.session_state[l_state_key] = upd_l
                    picked_l_id = getattr(upd_l, "selected_id", None)
                    if picked_l_id and picked_l_id in node_ids and picked_l_id != target:
                        st.session_state.lineage_focus_target = picked_l_id
                        st.session_state.lineage_focus_banner = picked_l_id
                        st.rerun()
                except Exception:
                    st.mermaid_chart(build_lineage_mermaid(target, impact))
            else:
                mermaid_src = build_lineage_mermaid(target, impact)
                st.mermaid_chart(mermaid_src)

            with st.expander("查看原始血缘节点列表与边明细", expanded=False):
                col_up, col_down = st.columns(2)
                with col_up:
                    st.write("**上游依赖 (Upstream)**")
                    st.write(impact.get("upstream_nodes") or ["无上游节点"])
                with col_down:
                    st.write("**下游影响 (Downstream)**")
                    st.write(impact.get("downstream_nodes") or ["无下游节点"])
                all_edges = (impact.get("upstream_edges") or []) + (impact.get("downstream_edges") or [])
                if all_edges:
                    st.dataframe(pd.DataFrame(all_edges), use_container_width=True)

    with tab_quality:
        quality_p = cfg.resolve_path(cfg.quality_report_path) or Path(cfg.quality_report_path)
        q_report = _load_json_file(quality_p)
        if not q_report:
            st.warning(f"未找到质量报告文件：{cfg.quality_report_path}")
            return

        summary = q_report.get("dbt_summary", {})
        integrity = q_report.get("integrity_checks", {})

        k1, k2, k3, k4 = st.columns(4)
        k1.metric("dbt 模型数", summary.get("total_models", 0), delta=f"通过 {summary.get('passed_models', 0)}")
        k2.metric("dbt 测试总数", summary.get("total_tests", 0), delta=f"失败 {summary.get('failed_tests', 0)}")
        k3.metric("客户复购率", f"{integrity.get('repeat_purchase_rate', 0) * 100:.2f}%", delta=f"{integrity.get('repeat_customers', 0)} 复购客户")
        k4.metric("支付聚合相对偏差", f"{integrity.get('payment_relative_diff', 0):.2e}")

        row_counts = q_report.get("table_row_counts") or {}
        if row_counts:
            st.subheader("数仓各层表行数核验")
            rc_df = pd.DataFrame([{"表名": k, "行数": v} for k, v in sorted(row_counts.items())])
            st.dataframe(rc_df, use_container_width=True, height=280)

        tests_list = q_report.get("tests") or []
        if tests_list:
            st.subheader("dbt 质量断言明细")
            status_filter = st.selectbox("按状态筛选", ["全部", "pass", "fail", "warn"], key="qual_filter")
            filtered = tests_list if status_filter == "全部" else [t for t in tests_list if t.get("status") == status_filter]
            st.dataframe(pd.DataFrame(filtered), use_container_width=True, height=320)


# =====================================================================
# Page 4: 指标治理、冷启动探测与自进化记忆
# =====================================================================
def render_view_metrics_evolution(cfg: WarehouseConfig) -> None:
    with st.container(border=True):
        st.markdown("### 🧬 指标治理、冷启动探测与自进化记忆  :green-badge[14 官方认证指标 · sqlglot 校验]")

    tab_cert, tab_draft, tab_profiler, tab_evo = st.tabs(
        [
            "官方认证指标 (Certified)",
            "探测草稿与归档池 (Draft)",
            "冷启动新库探测 (Profiler)",
            "自进化记忆与回滚 (EvolutionStore)",
        ]
    )

    mstore = MetricsStore(cfg)

    with tab_cert:
        certified = mstore.list_metrics(tier="certified")
        st.subheader(f"官方认证核心指标（{len(certified)} 个）")
        if certified:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "name": m.get("name"),
                            "中文名": m.get("display_name"),
                            "业务域": m.get("domain", "通用"),
                            "层级": f"L{m.get('level', 1)}",
                            "基表": m.get("base_table"),
                            "类型": m.get("metric_type"),
                            "AI 口径提示": m.get("ai_hint") or "",
                        }
                        for m in certified
                    ]
                ),
                use_container_width=True,
                height=300,
            )

        st.subheader("新增 / 更新官方认证指标（sqlglot + DuckDB EXPLAIN 实时校验并注册血缘）")
        with st.form("upsert_metric_form"):
            c1, c2, c3 = st.columns(3)
            m_name = c1.text_input("指标英文标识 (name)", placeholder="例如：avg_installments_paid")
            m_display = c2.text_input("中文展示名", placeholder="例如：平均分期期数")
            m_domain = c3.selectbox("所属业务域", ["交易营收", "履约供应链", "商户授信风控", "通用"])
            c4, c5, c6 = st.columns(3)
            m_table = c4.text_input("基表 (base_table)", value="marts.fct_orders")
            m_type = c5.selectbox("指标类型", ["additive", "ratio"])
            m_gran = c6.text_input("粒度", value="order")
            m_expr = st.text_input("SQL 聚合表达式", placeholder="例如：AVG(max_payment_installments)")
            m_filter = st.text_input("可选过滤条件 (WHERE 子句，不含 WHERE)", placeholder="例如：is_delivered = TRUE")
            m_dims = st.text_input("可下钻维度（逗号分隔）", value="customer_state,primary_payment_type")
            m_syns = st.text_input("同义词（逗号分隔）", placeholder="例如：分期数,平均分期")
            m_hint = st.text_input("AI 口径约束提示 (ai_hint)", placeholder="例如：仅统计已送达订单")
            submitted = st.form_submit_button("校验并注册为认证指标")

        if submitted:
            try:
                metric_def = MetricDefinition(
                    name=m_name,
                    display_name=m_display or m_name,
                    synonyms=[s.strip() for s in m_syns.split(",") if s.strip()],
                    sql_expression=m_expr,
                    base_table=m_table,
                    granularity=m_gran,
                    filter_condition=m_filter.strip() or None,
                    metric_type=m_type,
                    drill_down_dimensions=[d.strip() for d in m_dims.split(",") if d.strip()],
                    is_custom=True,
                    tier="certified",
                    domain=m_domain,
                    ai_hint=m_hint.strip() or None,
                )
                res = mstore.upsert_metric(metric_def)
                st.success(f"指标 `{m_name}` {res['status']} 成功！已提取上游字段依赖并同步注册到 lineage.json。")
                st.json(res["upstream_dependencies"])
            except (MetricValidationError, ValueError) as exc:
                st.error(f"指标校验失败：{exc}")

    with tab_draft:
        drafts = mstore.list_metrics(tier="draft")
        deprecated = mstore.list_metrics(tier="deprecated")
        st.subheader(f"冷启动探测草稿（{len(drafts)} 个）与已废弃字段（{len(deprecated)} 个）")
        st.caption("草稿与废弃字段不会出现在首页驾驶舱和业务归因下拉框中，避免命名污染与误用。")
        pool = drafts + deprecated
        if pool:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "name": m.get("name"),
                            "tier": m.get("tier"),
                            "display_name": m.get("display_name"),
                            "base_table": m.get("base_table"),
                            "sql_expression": m.get("sql_expression"),
                        }
                        for m in pool
                    ]
                ),
                use_container_width=True,
                height=320,
            )

    with tab_profiler:
        st.subheader("任意 DuckDB 数仓冷启动自动探测")
        db_input = st.text_input("DuckDB 文件路径", value=cfg.duckdb_path, key="prof_db_path")
        schemas_input = st.text_input("扫描 Schema（留空扫描全部非系统 Schema，逗号分隔）", value="marts", key="prof_schemas")
        if st.button("开始冷启动探测", key="run_profiler_btn"):
            try:
                schema_list = [s.strip() for s in schemas_input.split(",") if s.strip()] or None
                with st.spinner("正在扫描表结构、主外键候选、枚举值与推荐指标..."):
                    prof = profile_duckdb(db_input, schemas=schema_list)
                st.session_state.profile_result = prof
            except Exception as exc:
                st.error(f"探测失败：{exc}")

        if st.session_state.profile_result:
            prof = st.session_state.profile_result
            tables_prof = prof.get("tables", {})
            draft_cnt = len((prof.get("draft_semantic_dict") or {}).get("metrics") or [])
            st.success(f"探测完成：共发现 {len(tables_prof)} 张表，生成 {draft_cnt} 条推荐指标草稿。")
            summary_rows = [
                {
                    "表名": tbl,
                    "角色": meta.get("role"),
                    "行数": meta.get("row_count"),
                    "主键候选": ", ".join(meta.get("pk_candidates") or []),
                    "时间列": ", ".join((meta.get("time_ranges") or {}).keys()),
                }
                for tbl, meta in tables_prof.items()
            ]
            st.dataframe(pd.DataFrame(summary_rows), use_container_width=True)
            with st.expander("查看完整冷启动语义草稿 JSON"):
                st.json(prof)

    with tab_evo:
        evo = EvolutionStore(config=cfg)
        st.subheader(f"自进化记忆库（当前版本：v{evo.get_current_version()}）")
        entries = evo.list_entries()
        if not entries:
            st.info("当前暂无激活的自进化记忆条目（可在问数消歧时勾选“记住该术语口径”，或在下方手动录入）。")
        else:
            for e in entries:
                eid = e["entry_id"]
                with st.container(border=True):
                    c1, c2 = st.columns([5, 1])
                    c1.markdown(f"**{eid}** (`{e['kind']}` · v{e['version']})")
                    c1.json(e["payload"])
                    if c2.button("一键回滚", key=f"rb_{eid}"):
                        rb_res = evo.rollback_entry(eid, reason="web_ui_manual_rollback")
                        st.success(f"已回滚 `{eid}` 到版本 v{rb_res['version']}")
                        st.rerun()

        with st.expander("手动录入术语记忆", expanded=False):
            with st.form("add_term_form"):
                t_alias = st.text_input("业务口语别名", placeholder="例如：核心营收")
                t_target = st.text_input("映射标准指标/字段", placeholder="例如：delivered_gmv")
                t_desc = st.text_input("口径说明", placeholder="用户确认采用实际签收口径")
                if st.form_submit_button("写入术语记忆"):
                    try:
                        evo.remember_terminology(t_alias, t_target, description=t_desc, confirmed_by_user=True)
                        st.success(f"已记住术语映射：{t_alias} -> {t_target}")
                        st.rerun()
                    except EvolutionValidationError as exc:
                        st.error(str(exc))

        history = evo.get_history()
        if history:
            with st.expander("查看版本审计日志 (History)"):
                st.dataframe(pd.DataFrame(history), use_container_width=True)


# =====================================================================
# Page 5: 活体评测看板与题库管理
# =====================================================================
def render_view_eval(cfg: WarehouseConfig) -> None:
    with st.container(border=True):
        st.markdown("### 🎯 活体评测看板与测试题库管理  :violet-badge[50 道基准种子题 · 三轮零退化门禁]")

    tab_board, tab_bank = st.tabs(["三轮评测对比看板", "测试题库管理台 (CRUD)"])

    with tab_board:
        reports_dir = ROOT_DIR / "eval" / "reports"
        three_round = _load_json_file(reports_dir / "three_round_comparison.json")
        latest = _load_json_file(reports_dir / "latest_report.json")

        if three_round and three_round.get("rounds"):
            mode = three_round.get("mode", "unknown")
            live_flag = "真实大模型实测" if three_round.get("live_llm_evaluated") else "确定性离线钩子验证"
            st.info(
                f"三轮评测对比报告已加载（模式：`{mode}` / {live_flag}，"
                f"零退化门禁：`{'通过' if three_round.get('zero_regression') else '未通过'}`，"
                f"生成时间：{three_round.get('generated_at', '-')}）"
            )
            if three_round.get("note"):
                st.caption(three_round["note"])
            rounds_data = three_round["rounds"]
            rows = [{"round": k, **v} for k, v in rounds_data.items()] if isinstance(rounds_data, dict) else list(rounds_data)
            summary_rows = [{k: v for k, v in r.items() if not isinstance(v, (dict, list))} for r in rows]
            df_rounds = pd.DataFrame(summary_rows)
            st.dataframe(df_rounds, use_container_width=True)

            metric_cols = [c for c in ["table_recall", "safety_guardrail_hit_rate", "first_pass_success_rate", "final_consistency_rate"] if c in df_rounds.columns]
            round_label_col = "round_name" if "round_name" in df_rounds.columns else df_rounds.columns[0]
            if metric_cols:
                melted = df_rounds.melt(id_vars=[round_label_col], value_vars=metric_cols, var_name="指标", value_name="得分")
                fig = px.bar(melted, x="指标", y="得分", color=round_label_col, barmode="group", title="三轮对比核心指标")
                fig.update_yaxes(range=[0, 1.08])
                st.plotly_chart(fig, use_container_width=True)
        elif latest:
            st.info(f"当前展示基线评测报告 `latest_report.json`（总题数：{latest.get('total_questions', 0)}）")
        else:
            st.warning("暂未发现评测报告，请先运行 `scripts/run_eval.py`。")

        if latest:
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("总测试题数", latest.get("total_questions", 0))
            m2.metric("表召回率", f"{latest.get('table_recall', 0) * 100:.1f}%")
            m3.metric("安全拦截命中率", f"{latest.get('safety_guardrail_hit_rate', 0) * 100:.1f}%")
            m4.metric("自愈后最终一致率", f"{latest.get('final_consistency_rate', 0) * 100:.1f}%")

            c_left, c_right = st.columns(2)
            with c_left:
                bp = latest.get("by_business_process") or {}
                if bp:
                    st.subheader("按 5 段业务过程分布")
                    st.dataframe(pd.DataFrame([{"业务过程": k, **v} for k, v in bp.items()]), use_container_width=True)
            with c_right:
                qt = latest.get("by_question_type") or {}
                if qt:
                    st.subheader("按 5 类题型分布")
                    st.dataframe(pd.DataFrame([{"题型": k, **v} for k, v in qt.items()]), use_container_width=True)

    with tab_bank:
        bank_choice = st.radio(
            "选择查看题库",
            ["自定义与回归题库 (eval/custom_questions.json)", "50 道种子基准题库 (eval/seed_questions.json)"],
            horizontal=True,
            key="qb_source_choice",
        )
        is_custom = bank_choice.startswith("自定义")
        bank_path = ROOT_DIR / "eval" / ("custom_questions.json" if is_custom else "seed_questions.json")
        qbank = QuestionBank(bank_path=bank_path, duckdb_path=cfg.duckdb_path, config=cfg)

        f1, f2, f3 = st.columns(3)
        search_kw = f1.text_input("关键词搜索", key="qb_search")
        stage_filter = f2.selectbox("业务过程筛选", ["全部", "招商转化", "分期支付", "跨州履约", "售后评价", "商户授信预警", "通用"], key="qb_stage_f")
        status_filter = f3.selectbox("状态筛选", ["全部", "active", "regression_guard", "pending_fix"], key="qb_status_f")

        items = qbank.list_questions(
            business_stage=None if stage_filter == "全部" else stage_filter,
            status=None if status_filter == "全部" else status_filter,
            search=search_kw or None,
        )
        st.write(f"共检索到 **{len(items)}** 道测试题。")
        if items:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "id": it.get("id"),
                            "business_stage": it.get("business_stage"),
                            "question_type": it.get("question_type"),
                            "status": it.get("status"),
                            "question": it.get("question"),
                            "expected_sql": it.get("expected_sql"),
                        }
                        for it in items
                    ]
                ),
                use_container_width=True,
                height=300,
            )

        if is_custom:
            col_add, col_edit = st.columns(2)
            with col_add:
                with st.form("add_question_form"):
                    st.subheader("新增测试题（自动 DuckDB 校验并冻结结果快照）")
                    nq_text = st.text_input("问题文本")
                    nq_stage = st.selectbox("业务过程", ["招商转化", "分期支付", "跨州履约", "售后评价", "商户授信预警", "通用"])
                    nq_type = st.selectbox("题型", ["口径反问", "防膨胀连表", "同环比时间计算", "异动归因", "血缘排查", "回归保护"])
                    nq_sql = st.text_area("标准 SQL (SELECT/WITH)")
                    if st.form_submit_button("校验并添加题目"):
                        try:
                            created = qbank.add_question(nq_text, nq_stage, nq_type, nq_sql)
                            st.success(f"添加成功：`{created['id']}`，快照行数：{created['snapshot']['row_count']}")
                            st.rerun()
                        except (QuestionVerificationError, ValueError) as exc:
                            st.error(f"添加失败：{exc}")

            with col_edit:
                st.subheader("修改 / 删除自定义题目")
                if items:
                    edit_id = st.selectbox("选择题目 ID", [it["id"] for it in items], key="qb_edit_id")
                    new_status = st.selectbox("更新状态", ["active", "regression_guard", "pending_fix"], key="qb_edit_status")
                    b1, b2 = st.columns(2)
                    if b1.button("更新状态", key="qb_update_btn"):
                        qbank.update_question(edit_id, status=new_status, reverify=False)
                        st.success(f"已更新 `{edit_id}` 状态为 `{new_status}`")
                        st.rerun()
                    if b2.button("删除题目", key="qb_delete_btn"):
                        qbank.delete_question(edit_id)
                        st.success(f"已删除 `{edit_id}`")
                        st.rerun()
                else:
                    st.info("自定义题库暂无题目，可在问数页对话后点击“一键转入测试题库”或左侧表单新增。")


def _render_top_navbar(cfg: WarehouseConfig, is_live_llm: bool, model_label: str) -> str:
    """Top global capsule navigation bar (Brand | 4-view Segmented Pills | Engine & Params Popover)."""
    view_options = ["cockpit", "chat", "governance", "admin"]
    view_labels = {
        "cockpit": "📊 经营指标驾驶舱",
        "chat": "🔍 智能问数与归因",
        "governance": "🕸️ 血缘与质量巡检",
        "admin": "🧪 指标治理与评测",
    }

    pending_v = st.session_state.pop("_pending_active_view", None)
    if pending_v in view_options:
        st.session_state.active_view = pending_v
        st.session_state["top_nav_segmented"] = pending_v

    cur_v = st.session_state.get("active_view", "cockpit")
    if cur_v not in view_options:
        cur_v = "cockpit"
    if "top_nav_segmented" not in st.session_state or st.session_state["top_nav_segmented"] not in view_options:
        st.session_state["top_nav_segmented"] = cur_v

    with st.container(border=True):
        nav_l, nav_c, nav_r = st.columns([2.2, 5.8, 2.0], vertical_alignment="center")
        with nav_l:
            st.markdown("### 🛒 Olist Data Agent")
        with nav_c:
            picked = st.segmented_control(
                "全局导航",
                options=view_options,
                format_func=lambda k: view_labels[k],
                label_visibility="collapsed",
                key="top_nav_segmented",
            )
            if picked and picked in view_options:
                st.session_state.active_view = picked
        with nav_r:
            with st.popover("⚙️ 引擎与参数", use_container_width=True):
                if is_live_llm:
                    st.caption(f"运行模式：**真实大模型** (`{model_label}`)")
                    st.caption("密钥仅在服务端从本地 `.env` 读取，绝不暴露至网页。")
                else:
                    st.caption("运行模式：**离线规则演示**（所有 SQL 均直查真实 DuckDB）")
                    st.caption("在本地 `.env` 配置密钥后刷新即可切换真实大模型。")

                st.divider()
                load_dotenv(ROOT_DIR / ".env", override=False)
                env_probe = LLMConfig.from_env(
                    model=st.session_state.session_model.strip() or None,
                )
                if st.button("🔄 打开 / 刷新在线模型列表", key="fetch_models_btn", use_container_width=True):
                    probe_cfg = LLMConfig.from_env()
                    models, err = fetch_available_models(probe_cfg)
                    st.session_state.session_available_models = models
                    st.session_state.session_models_error = err

                if st.session_state.session_models_error:
                    st.warning(st.session_state.session_models_error)

                avail = st.session_state.session_available_models
                if avail:
                    current_m = st.session_state.session_model or env_probe.model
                    default_idx = avail.index(current_m) if current_m in avail else 0
                    chosen_model = st.selectbox(
                        f"选择模型并设为默认（共 {len(avail)} 个）",
                        options=avail,
                        index=default_idx,
                        key="online_model_select",
                    )
                    if chosen_model and chosen_model != env_probe.model:
                        st.session_state.session_model = chosen_model
                        save_default_model(chosen_model, ROOT_DIR / ".env")
                    elif chosen_model and not st.session_state.session_model:
                        st.session_state.session_model = chosen_model
                    st.success(f"已设为默认模型：{chosen_model}")

    return str(st.session_state.get("active_view", "cockpit"))


def render_view_admin_combined(cfg: WarehouseConfig) -> None:
    """Combined governance & evaluation hub (Metrics/Evolution + Live Eval/Question Bank)."""
    tab_m, tab_e = st.tabs(["🧬 指标治理与冷启动探测", "🎯 活体评测与测试题库"])
    with tab_m:
        render_view_metrics_evolution(cfg)
    with tab_e:
        render_view_eval(cfg)


def main() -> None:
    _init_session_state()
    _inject_unified_shell_css()
    cfg = _get_config()
    agent, is_live_llm = _build_agent(cfg)

    active_view = _render_top_navbar(cfg, is_live_llm, agent.llm_config.model)

    if active_view == "chat":
        render_view_chat(cfg, agent, is_live_llm, "governance")
    elif active_view == "governance":
        render_view_governance(cfg, agent)
    elif active_view == "admin":
        render_view_admin_combined(cfg)
    else:
        render_view_cockpit(cfg, agent, "chat", "governance")


if __name__ == "__main__":
    main()
