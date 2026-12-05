"""Olist Data Agent — 4-View Interactive Governance, Analytics & Eval Platform."""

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

from agent.client import DataAgentClient, LLMConfig, fetch_available_models, redact_secrets
from agent.disambiguator import DisambiguationResult
from eval.question_bank import QuestionBank, QuestionVerificationError
from mcp_server.config import WarehouseConfig, load_config
from mcp_server.evolution_store import EvolutionStore, EvolutionValidationError
from mcp_server.metrics_store import MetricDefinition, MetricsStore, MetricValidationError
from mcp_server.profiler import profile_duckdb
from web.offline_demo import offline_demo_hook

st.set_page_config(
    page_title="Olist 智能问数与数仓治理平台",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)


def _init_session_state() -> None:
    if "chat_history" not in st.session_state:
        st.session_state.chat_history = []
    if "pending_disambiguation" not in st.session_state:
        st.session_state.pending_disambiguation = None
    if "pending_question" not in st.session_state:
        st.session_state.pending_question = None
    if "session_api_key" not in st.session_state:
        st.session_state.session_api_key = ""
    if "session_base_url" not in st.session_state:
        st.session_state.session_base_url = ""
    if "session_model" not in st.session_state:
        st.session_state.session_model = ""
    if "session_available_models" not in st.session_state:
        st.session_state.session_available_models = []
    if "session_models_error" not in st.session_state:
        st.session_state.session_models_error = None
    if "profile_result" not in st.session_state:
        st.session_state.profile_result = None


def _get_config() -> WarehouseConfig:
    return load_config()


def _build_agent(cfg: WarehouseConfig) -> tuple[DataAgentClient, bool]:
    api_key = st.session_state.session_api_key.strip() or None
    base_url = st.session_state.session_base_url.strip() or None
    model = st.session_state.session_model.strip() or None
    llm_cfg = LLMConfig.from_env(api_key=api_key, base_url=base_url, model=model)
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


def _render_attribution_charts(attr: dict[str, Any]) -> None:
    if attr.get("status") != "ok":
        st.warning(attr.get("error") or attr.get("reason") or "归因分析未能完成。")
        return

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("基期值", f"{attr.get('baseline_value', 0):.4f}")
    c2.metric("目标期值", f"{attr.get('target_value', 0):.4f}")
    delta_val = attr.get("delta", 0.0)
    delta_pct = attr.get("delta_pct")
    pct_str = f"{delta_pct:+.2f}%" if delta_pct is not None else None
    c3.metric("绝对变化", f"{delta_val:+.4f}", delta=pct_str)
    c4.metric("指标类型", "比率型 (Ratio)" if attr.get("metric_type") == "ratio" else "累加型 (Additive)")

    st.info(attr.get("conclusion", ""))

    drivers_map: dict[str, list[dict[str, Any]]] = attr.get("dimension_drivers") or {}
    ranking: list[dict[str, Any]] = attr.get("dimension_ranking") or []
    if not drivers_map:
        return

    dim_names = [r["dimension"] for r in ranking if r["dimension"] in drivers_map] or list(drivers_map.keys())
    selected_dim = st.selectbox("选择下钻归因维度", dim_names, key=f"attr_dim_{id(attr)}")
    slices = drivers_map.get(selected_dim, [])
    if not slices:
        return

    df_slices = pd.DataFrame(slices)
    effect_col = "total_effect" if attr.get("metric_type") == "ratio" else "delta"

    if attr.get("metric_type") == "ratio" and {"rate_effect", "mix_shift_effect"}.issubset(df_slices.columns):
        fig = go.Figure()
        fig.add_trace(
            go.Bar(name="组内率变化 (Rate Effect)", x=df_slices["value"], y=df_slices["rate_effect"])
        )
        fig.add_trace(
            go.Bar(name="结构占比偏移 (Mix Shift)", x=df_slices["value"], y=df_slices["mix_shift_effect"])
        )
        fig.update_layout(
            barmode="relative",
            title=f"维度 [{selected_dim}] Top 归因拆解（率效应 + 结构效应）",
            xaxis_title=selected_dim,
            yaxis_title="对整体比率的影响",
            height=380,
        )
    else:
        colors = ["#2E7D32" if v >= 0 else "#C62828" for v in df_slices[effect_col]]
        fig = go.Figure(
            go.Bar(
                x=df_slices["value"],
                y=df_slices[effect_col],
                marker_color=colors,
                text=[f"{v:+.2f}" for v in df_slices[effect_col]],
                textposition="outside",
            )
        )
        fig.update_layout(
            title=f"维度 [{selected_dim}] Top 归因贡献",
            xaxis_title=selected_dim,
            yaxis_title="变化量 (Delta)",
            height=380,
        )
    st.plotly_chart(fig, use_container_width=True)
    st.dataframe(df_slices, use_container_width=True)


# =====================================================================
# View 1: 问数与异动归因
# =====================================================================
def render_view_chat(cfg: WarehouseConfig, agent: DataAgentClient, is_live_llm: bool) -> None:
    st.header("💬 智能问数与多维异动归因")

    if is_live_llm:
        st.success(f"当前运行模式：真实大模型 ({agent.llm_config.provider} / {agent.llm_config.model})")
    else:
        st.info(
            "当前运行模式：**离线规则演示模式**（未检测到 `COMMAND_CODE_API_KEY` / `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` / `DASHSCOPE_API_KEY`）。"
            "所有 SQL 均在真实 DuckDB 数仓执行；在左侧边栏填入 API Key 即可一键切换真实大模型。"
        )

    with st.expander("⚡ 快速多维异动归因分析（直接调用归因引擎）", expanded=False):
        store = MetricsStore(cfg)
        metric_names = [m["name"] for m in store.list_metrics() if m.get("name")]
        col_a, col_b, col_c, col_d = st.columns([2, 1, 1, 1])
        chosen_metric = col_a.selectbox("选择指标", metric_names or ["gmv_paid"], key="quick_attr_metric")
        base_period = col_b.text_input("基期 (YYYY-MM)", value="2026-09", key="quick_attr_base")
        tgt_period = col_c.text_input("目标期 (YYYY-MM)", value="2026-10", key="quick_attr_tgt")
        top_k = col_d.number_input("Top K", min_value=3, max_value=15, value=5, key="quick_attr_topk")
        if st.button("运行异动归因", key="run_quick_attr"):
            with st.spinner("正在执行多维归因拆解..."):
                attr_res = agent.mcp.run_attribution(
                    metric_name=chosen_metric,
                    baseline_period=base_period,
                    target_period=tgt_period,
                    top_k=int(top_k),
                )
            _render_attribution_charts(attr_res)

    st.markdown("**快捷示例提问：**")
    q_cols = st.columns(4)
    sample_prompts = [
        "查看最近几个月成交额趋势",
        "各州延误率对比是多少",
        "商户授信风险等级分布",
        "演示一次 SQL 报错自愈过程",
    ]
    triggered_sample: str | None = None
    for idx, sample in enumerate(sample_prompts):
        if q_cols[idx].button(sample, key=f"sample_q_{idx}"):
            triggered_sample = sample

    # Render existing chat turns
    qbank = QuestionBank(bank_path=ROOT_DIR / "eval" / "custom_questions.json", duckdb_path=cfg.duckdb_path, config=cfg)
    for idx, turn in enumerate(st.session_state.chat_history):
        with st.chat_message("user"):
            st.write(turn["question"])
        with st.chat_message("assistant"):
            st.write(turn.get("answer", ""))

            if turn.get("rows"):
                df_res = pd.DataFrame(turn["rows"])
                st.dataframe(df_res, use_container_width=True)
                if len(df_res.columns) >= 2 and len(df_res) > 1:
                    num_cols = df_res.select_dtypes(include="number").columns.tolist()
                    if num_cols:
                        fig = px.bar(df_res, x=df_res.columns[0], y=num_cols[0], title=f"{num_cols[0]} 分布")
                        st.plotly_chart(fig, use_container_width=True)

            if turn.get("attribution"):
                _render_attribution_charts(turn["attribution"])

            with st.expander("🔍 查看生成的 SQL 与报错自愈轨迹"):
                if turn.get("sql"):
                    st.code(turn["sql"], language="sql")
                meta_cols = st.columns(3)
                meta_cols[0].metric("执行状态", turn.get("status", "-"))
                meta_cols[1].metric("重试次数", turn.get("attempts_used", 0))
                meta_cols[2].metric("召回表数", len(turn.get("tables_recalled") or []))
                if turn.get("trace"):
                    st.json(turn["trace"])

            # One-click export to question bank
            if turn.get("sql"):
                with st.popover("📌 一键转入测试题库", use_container_width=False):
                    stage = st.selectbox(
                        "业务过程",
                        ["招商转化", "分期支付", "跨州履约", "售后评价", "商户授信预警", "通用"],
                        index=5,
                        key=f"qb_stage_{idx}",
                    )
                    qtype = st.selectbox(
                        "题型",
                        ["口径反问", "防膨胀连表", "同环比时间计算", "异动归因", "血缘排查", "回归保护"],
                        index=5,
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
                                generated_sql=turn["sql"],
                                corrected_sql=corrected_sql or None,
                                business_stage=stage,
                                question_type=qtype,
                                expected_tables=turn.get("tables_recalled") or [],
                            )
                            st.success(f"已写入题库：`{saved['id']}`（状态：{saved['status']}）")
                        except QuestionVerificationError as exc:
                            st.error(f"写入失败（DuckDB 校验未通过）：{exc}")

    # Pending multi-caliber disambiguation UI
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

    user_input = st.chat_input("输入业务问题（支持自然语言查数、口径消歧、自愈演示）...")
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
# View 2: 血缘影响与质量巡检
# =====================================================================
def render_view_governance(cfg: WarehouseConfig, agent: DataAgentClient) -> None:
    st.header("🕸️ 字段血缘影响分析与 dbt 质量巡检")

    tab_lineage, tab_quality = st.tabs(["血缘影响追踪 (Lineage)", "dbt 质量巡检报告 (Quality)"])

    with tab_lineage:
        lineage = _load_json_file(Path(cfg.lineage_path))
        nodes = lineage.get("nodes") or {}
        node_ids = sorted(nodes.keys()) if isinstance(nodes, dict) else [n.get("id", "") for n in nodes]
        c1, c2, c3 = st.columns([3, 1, 1])
        target = c1.selectbox("选择表 / 模型 / 指标节点", node_ids or ["marts.fct_orders"], key="lin_target")
        direction = c2.selectbox("追踪方向", ["both", "upstream", "downstream"], key="lin_dir")
        max_depth = c3.slider("最大深度", 1, 8, 5, key="lin_depth")

        if target:
            impact = agent.mcp.analyze_lineage_impact(target=target, direction=direction, max_depth=max_depth)
            m1, m2, m3 = st.columns(3)
            m1.metric("匹配起点", len(impact.get("matched_seeds") or []))
            m2.metric("上游依赖节点数", len(impact.get("upstream_nodes") or []))
            m3.metric("下游影响节点数", len(impact.get("downstream_nodes") or []))

            col_up, col_down = st.columns(2)
            with col_up:
                st.subheader("⬆️ 上游依赖 (Upstream)")
                st.write(impact.get("upstream_nodes") or ["无上游节点"])
            with col_down:
                st.subheader("⬇️ 下游影响 (Downstream)")
                st.write(impact.get("downstream_nodes") or ["无下游节点"])

            all_edges = (impact.get("upstream_edges") or []) + (impact.get("downstream_edges") or [])
            if all_edges:
                st.subheader("血缘边明细")
                st.dataframe(pd.DataFrame(all_edges), use_container_width=True)

    with tab_quality:
        q_report = _load_json_file(Path(cfg.quality_report_path))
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
            rc_df = pd.DataFrame(
                [{"表名": k, "行数": v} for k, v in sorted(row_counts.items())]
            )
            st.dataframe(rc_df, use_container_width=True, height=280)

        tests_list = q_report.get("tests") or []
        if tests_list:
            st.subheader("dbt 质量断言明细")
            status_filter = st.selectbox("按状态筛选", ["全部", "pass", "fail", "warn"], key="qual_filter")
            filtered = tests_list if status_filter == "全部" else [t for t in tests_list if t.get("status") == status_filter]
            st.dataframe(pd.DataFrame(filtered), use_container_width=True, height=320)


# =====================================================================
# View 3: 指标管理、冷启动探测与自进化记忆
# =====================================================================
def render_view_metrics_evolution(cfg: WarehouseConfig) -> None:
    st.header("🧬 在线指标管理、冷启动探测与自进化记忆")

    tab_metrics, tab_profiler, tab_evo = st.tabs(
        ["在线自定义指标 (MetricsStore)", "冷启动新库探测 (Profiler)", "自进化记忆与回滚 (EvolutionStore)"]
    )

    with tab_metrics:
        mstore = MetricsStore(cfg)
        existing_metrics = mstore.list_metrics()
        st.subheader(f"当前已注册指标（{len(existing_metrics)} 个）")
        if existing_metrics:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "name": m.get("name"),
                            "display_name": m.get("display_name"),
                            "base_table": m.get("base_table"),
                            "metric_type": m.get("metric_type"),
                            "sql_expression": m.get("sql_expression"),
                            "is_custom": m.get("is_custom", False),
                        }
                        for m in existing_metrics
                    ]
                ),
                use_container_width=True,
                height=260,
            )

        st.subheader("新增 / 更新自定义指标（sqlglot + DuckDB EXPLAIN 实时校验并注册血缘）")
        with st.form("upsert_metric_form"):
            c1, c2 = st.columns(2)
            m_name = c1.text_input("指标英文标识 (name)", placeholder="例如：avg_installments_paid")
            m_display = c2.text_input("中文展示名", placeholder="例如：平均分期期数")
            c3, c4, c5 = st.columns(3)
            m_table = c3.text_input("基表 (base_table)", value="marts.fct_orders")
            m_type = c4.selectbox("指标类型", ["additive", "ratio"])
            m_gran = c5.text_input("粒度", value="order")
            m_expr = st.text_input("SQL 聚合表达式", placeholder="例如：AVG(max_installments)")
            m_filter = st.text_input("可选过滤条件 (WHERE 子句，不含 WHERE)", placeholder="例如：order_status = 'delivered'")
            m_dims = st.text_input("可下钻维度（逗号分隔）", value="customer_state,primary_payment_type")
            m_syns = st.text_input("同义词（逗号分隔）", placeholder="例如：分期数,平均分期")
            submitted = st.form_submit_button("校验并注册指标")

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
                )
                res = mstore.upsert_metric(metric_def)
                st.success(f"指标 `{m_name}` {res['status']} 成功！已提取上游字段依赖并同步注册到 lineage.json。")
                st.json(res["upstream_dependencies"])
            except (MetricValidationError, ValueError) as exc:
                st.error(f"指标校验失败：{exc}")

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
            st.success(f"探测完成：共发现 {len(tables_prof)} 张表，生成 {len(prof.get('recommended_metrics', []))} 条推荐指标草稿。")
            summary_rows = [
                {
                    "表名": tbl,
                    "角色": meta.get("role"),
                    "行数": meta.get("row_count"),
                    "主键候选": ", ".join(meta.get("primary_key_candidates") or []),
                    "时间列": ", ".join(meta.get("time_columns") or []),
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
                t_target = st.text_input("映射标准指标/字段", placeholder="例如：gmv_paid")
                t_desc = st.text_input("口径说明", placeholder="用户确认采用支付成功口径")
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
# View 4: 活体评测看板与题库管理
# =====================================================================
def render_view_eval(cfg: WarehouseConfig) -> None:
    st.header("🎯 活体评测看板与测试题库管理")

    tab_board, tab_bank = st.tabs(["三轮评测对比看板", "测试题库管理台 (CRUD)"])

    with tab_board:
        reports_dir = ROOT_DIR / "eval" / "reports"
        three_round_path = reports_dir / "three_round_comparison.json"
        latest_path = reports_dir / "latest_report.json"

        three_round = _load_json_file(three_round_path)
        latest = _load_json_file(latest_path)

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
            if isinstance(rounds_data, dict):
                rows = [{"round": k, **v} for k, v in rounds_data.items()]
            else:
                rows = list(rounds_data)
            summary_rows = [
                {k: v for k, v in r.items() if not isinstance(v, (dict, list))}
                for r in rows
            ]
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
                    st.info("自定义题库暂无题目，可在视图 1 对话后点击“一键转入测试题库”或左侧表单新增。")


def main() -> None:
    _init_session_state()
    cfg = _get_config()

    with st.sidebar:
        st.title("🛒 Olist Data Agent")
        st.caption("电商供应链与商户授信智能分析平台")
        view = st.radio(
            "导航视图",
            [
                "1. 智能问数与归因",
                "2. 血缘与质量巡检",
                "3. 指标探测与进化",
                "4. 活体评测与题库",
            ],
            key="nav_view",
        )
        st.divider()
        with st.expander("🔑 大模型与在线模型选择", expanded=False):
            env_probe = LLMConfig.from_env(
                api_key=st.session_state.session_api_key.strip() or None,
                base_url=st.session_state.session_base_url.strip() or None,
                model=st.session_state.session_model.strip() or None,
            )
            if env_probe.is_configured:
                st.caption(f"已检测到密钥 ({env_probe.provider})，接口: {env_probe.base_url or '默认'}")
            else:
                st.caption("未检测到密钥，当前使用离线演示模式")

            st.session_state.session_api_key = st.text_input(
                "API Key (Command Code / OpenAI / DeepSeek / DashScope)",
                value=st.session_state.session_api_key,
                type="password",
            )
            if st.session_state.session_api_key and st.button("清除页面临时密钥", key="clear_session_key"):
                st.session_state.session_api_key = ""
                st.rerun()
            st.caption("安全提示：密钥仅保存在服务端内存或本地 .env，不会写入日志、对话记录或页面源码。")
            st.session_state.session_base_url = st.text_input(
                "Base URL（留空使用默认）",
                value=st.session_state.session_base_url,
            )

            if st.button("🔄 获取在线模型列表", key="fetch_models_btn", use_container_width=True):
                probe_cfg = LLMConfig.from_env(
                    api_key=st.session_state.session_api_key.strip() or None,
                    base_url=st.session_state.session_base_url.strip() or None,
                )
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
                    f"选择在线模型（共 {len(avail)} 个）",
                    options=avail,
                    index=default_idx,
                    key="online_model_select",
                )
                st.session_state.session_model = chosen_model
            else:
                st.session_state.session_model = st.text_input(
                    "模型名称（留空自动匹配，或先点击上方获取列表）",
                    value=st.session_state.session_model,
                )

    agent, is_live_llm = _build_agent(cfg)

    if view.startswith("1."):
        render_view_chat(cfg, agent, is_live_llm)
    elif view.startswith("2."):
        render_view_governance(cfg, agent)
    elif view.startswith("3."):
        render_view_metrics_evolution(cfg)
    else:
        render_view_eval(cfg)


if __name__ == "__main__":
    main()
