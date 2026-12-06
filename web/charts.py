"""Reusable visualization components: 3-tier attribution card, Mermaid lineage DAG & mini charts."""

from __future__ import annotations

import re
from typing import Any

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from mcp_server.drilldown import get_dimension_label


def fmt_num_2(val: float | int | None, is_ratio: bool = False) -> str:
    """Format numbers cleanly with thousands separators and 2 decimals."""
    if val is None:
        return "-"
    v = float(val)
    if is_ratio and abs(v) <= 1.5:
        return f"{v * 100.0:.2f}%"
    if is_ratio:
        return f"{v:.2f}%"
    return f"{v:,.2f}"


def render_attribution_charts(attr: dict[str, Any]) -> None:
    """Unified 3-tier attribution card: Conclusion -> 50/50 Dual Horizontal Charts -> Collapsible Proofs."""
    if attr.get("status") != "ok":
        st.warning(attr.get("error") or attr.get("reason") or "归因分析未能完成。")
        return

    is_ratio = attr.get("metric_type") == "ratio"
    b_val = float(attr.get("baseline_value", 0.0) or 0.0)
    t_val = float(attr.get("target_value", 0.0) or 0.0)
    delta_val = float(attr.get("delta", 0.0) or 0.0)
    delta_pct = attr.get("delta_pct")
    pct_str = f"{delta_pct:+.2f}%" if delta_pct is not None else None

    with st.container(border=True):
        st.markdown("#### 💡 核心诊断结论")
        st.info(attr.get("conclusion", ""))

        c1, c2, c3, c4 = st.columns(4)
        c1.metric(f"基期 {attr.get('baseline_period', '')}", fmt_num_2(b_val, is_ratio))
        c2.metric(f"本期 {attr.get('target_period', '')}", fmt_num_2(t_val, is_ratio))
        abs_str = (
            f"{delta_val * 100.0:+.2f} pct"
            if (is_ratio and abs(b_val) <= 1.5 and abs(t_val) <= 1.5)
            else f"{delta_val:+,.2f}"
        )
        c3.metric("环比变化", abs_str, delta=pct_str)
        c4.metric("指标口径", "比率指标" if is_ratio else "总量指标")

        st.divider()

        col_left, col_right = st.columns([1, 1], gap="medium")

        with col_left:
            lmdi = attr.get("identity_decomposition")
            if lmdi and lmdi.get("factors"):
                st.markdown("**核心驱动拆解（量 vs 价）**", help=f"拆解公式：{lmdi['formula']}")
                df_lmdi = pd.DataFrame(lmdi["factors"]).sort_values(
                    "contribution", key=lambda s: s.abs(), ascending=True
                )
                fig_lmdi = px.bar(
                    df_lmdi,
                    x="contribution",
                    y="display_name",
                    orientation="h",
                    text=df_lmdi["contribution_share_pct"].map(lambda x: f"{x:.1f}%"),
                    color="contribution",
                    color_continuous_scale="RdYlGn",
                    labels={"display_name": "驱动因子", "contribution": "贡献值"},
                )
                fig_lmdi.update_traces(textposition="outside", cliponaxis=False)
                fig_lmdi.update_layout(
                    height=260,
                    margin=dict(l=8, r=36, t=12, b=10),
                    coloraxis_showscale=False,
                    yaxis_title="",
                )
                st.plotly_chart(fig_lmdi, use_container_width=True)
            elif is_ratio:
                st.markdown("**核心驱动拆解（发生率 vs 规模）**", help="将整体比率变化拆解为分子发生率变化与分母规模变化")
                bennet_df = pd.DataFrame(
                    [
                        {"因子": "规模结构影响", "贡献": float(attr.get("denominator_effect", 0.0))},
                        {"因子": "核心发生率影响", "贡献": float(attr.get("numerator_effect", 0.0))},
                    ]
                )
                fig_b = px.bar(
                    bennet_df,
                    x="贡献",
                    y="因子",
                    orientation="h",
                    text=bennet_df["贡献"].map(lambda v: f"{v:+.4f}"),
                    color="贡献",
                    color_continuous_scale="RdYlGn",
                )
                fig_b.update_traces(textposition="outside", cliponaxis=False)
                fig_b.update_layout(
                    height=260,
                    margin=dict(l=8, r=36, t=12, b=10),
                    coloraxis_showscale=False,
                    yaxis_title="",
                )
                st.plotly_chart(fig_b, use_container_width=True)
            else:
                st.markdown("**本期与基期对比**")
                sum_df = pd.DataFrame(
                    [
                        {"期次": f"基期 {attr.get('baseline_period', '')}", "数值": b_val},
                        {"期次": f"本期 {attr.get('target_period', '')}", "数值": t_val},
                    ]
                )
                fig_s = px.bar(
                    sum_df,
                    x="数值",
                    y="期次",
                    orientation="h",
                    text=sum_df["数值"].map(lambda v: f"{v:,.2f}"),
                )
                fig_s.update_traces(textposition="outside", cliponaxis=False)
                fig_s.update_layout(height=260, margin=dict(l=8, r=36, t=12, b=10), yaxis_title="")
                st.plotly_chart(fig_s, use_container_width=True)

        with col_right:
            drivers_map: dict[str, list[dict[str, Any]]] = attr.get("dimension_drivers") or {}
            adt_map: dict[str, list[dict[str, Any]]] = attr.get("adtributor_drivers") or {}
            ranking: list[dict[str, Any]] = attr.get("dimension_ranking") or []
            st.markdown("**主要影响维度排行**", help="结合变化幅度与体量占比综合定位最需关注的具体切片")
            if not drivers_map:
                df_slices = pd.DataFrame()
            else:
                dim_names = [r["dimension"] for r in ranking if r["dimension"] in drivers_map] or list(drivers_map.keys())
                ctrl1, ctrl2 = st.columns([1.2, 1.4])
                selected_dim = ctrl1.selectbox(
                    "下钻维度",
                    dim_names,
                    format_func=get_dimension_label,
                    key=f"attr_dim_{id(attr)}",
                    label_visibility="collapsed",
                )
                sort_mode = ctrl2.radio(
                    "排序",
                    ["智能综合排序", "按绝对影响"],
                    horizontal=True,
                    key=f"attr_sort_{id(attr)}",
                    label_visibility="collapsed",
                )
                use_adt = sort_mode.startswith("智能") and selected_dim in adt_map
                slices = adt_map.get(selected_dim, []) if use_adt else drivers_map.get(selected_dim, [])
                df_slices = pd.DataFrame(slices) if slices else pd.DataFrame()

                if not df_slices.empty:
                    effect_col = "total_effect" if is_ratio else "delta"
                    plot_df = df_slices.iloc[::-1].copy()
                    if is_ratio and {"rate_effect", "mix_shift_effect"}.issubset(plot_df.columns):
                        fig = go.Figure()
                        fig.add_trace(go.Bar(name="组内率变化", y=plot_df["value"], x=plot_df["rate_effect"], orientation="h"))
                        fig.add_trace(go.Bar(name="结构占比偏移", y=plot_df["value"], x=plot_df["mix_shift_effect"], orientation="h"))
                        fig.update_layout(
                            barmode="relative",
                            height=240,
                            margin=dict(l=8, r=16, t=10, b=10),
                            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
                            xaxis_title="对整体比率影响",
                            yaxis_title="",
                        )
                    else:
                        fig = px.bar(
                            plot_df,
                            x=effect_col,
                            y="value",
                            orientation="h",
                            text=plot_df["contribution_pct"].map(lambda x: f"{x:.1f}%") if "contribution_pct" in plot_df.columns else None,
                            color=effect_col,
                            color_continuous_scale="RdYlGn",
                            labels={"value": get_dimension_label(selected_dim), effect_col: "变化贡献"},
                        )
                        fig.update_traces(textposition="outside", cliponaxis=False)
                        fig.update_layout(
                            height=240,
                            margin=dict(l=8, r=36, t=10, b=10),
                            coloraxis_showscale=False,
                            yaxis_title="",
                        )
                    st.plotly_chart(fig, use_container_width=True)

        lmdi_info = attr.get("identity_decomposition")
        with st.expander("ℹ️ 数据口径与算法校验", expanded=False):
            tiers = attr.get("evidence_tiers") or {}
            st.caption(
                f"底层表：`{attr.get('base_table', '-')}` ｜ 时间列：`{attr.get('date_column', '-')}` ｜ "
                f"一级算法：{tiers.get('tier_1_arithmetic_identity', '-')} ｜ 二级算法：{tiers.get('tier_2_statistical_association', '-')}"
            )
            if lmdi_info:
                st.caption(f"LMDI-I 乘法恒等式：{lmdi_info.get('formula', '')}（守恒残差 `{lmdi_info.get('residual', 0.0):.2e}`）")
                st.dataframe(pd.DataFrame(lmdi_info["factors"]), use_container_width=True, hide_index=True)
            if not df_slices.empty:
                st.dataframe(df_slices, use_container_width=True, hide_index=True)

        pill_options = ["按州下钻", "按品类下钻", "按支付方式下钻"]
        picked_pill = st.pills(
            "快捷下钻",
            options=pill_options,
            selection_mode="single",
            key=f"attr_drill_pills_{id(attr)}",
        )
        if picked_pill:
            metric_n = attr.get("metric", "delivered_gmv")
            t_p = attr.get("target_period", "")
            dim_map = {
                "按州下钻": "买家所在州",
                "按品类下钻": "商品一级品类",
                "按支付方式下钻": "主支付方式",
            }
            st.session_state.prefilled_chat_question = (
                f"请针对 {t_p} 的 {metric_n}，按{dim_map[picked_pill]}进行下钻拆解"
            )


def _mermaid_node_id(name: str) -> str:
    return "n_" + re.sub(r"[^A-Za-z0-9_]", "_", name)


def build_lineage_mermaid(target: str, impact: dict[str, Any]) -> str:
    """Build a layered Mermaid flowchart LR from lineage impact edges."""
    edges = (impact.get("upstream_edges") or []) + (impact.get("downstream_edges") or [])
    nodes_seen: dict[str, str] = {target: target}
    edge_lines: list[str] = []
    seen_pairs: set[tuple[str, str]] = set()

    for e in edges[:45]:
        src = str(e.get("source") or e.get("source_table") or "")
        tgt = str(e.get("target") or "")
        if not src or not tgt:
            continue
        nodes_seen[src] = src
        nodes_seen[tgt] = tgt
        if (src, tgt) not in seen_pairs:
            seen_pairs.add((src, tgt))
            rel = e.get("relationship") or ""
            label = f"|{rel}|" if rel else ""
            edge_lines.append(f"    {_mermaid_node_id(src)} -->{label} {_mermaid_node_id(tgt)}")

    groups: dict[str, list[str]] = {
        "raw": [],
        "staging": [],
        "intermediate": [],
        "marts": [],
        "metric": [],
        "other": [],
    }
    for n in sorted(nodes_seen.keys()):
        prefix = n.split(".", 1)[0] if "." in n else "other"
        bucket = prefix if prefix in groups else "other"
        groups[bucket].append(n)

    layer_titles = [
        ("raw", "贴源层 Raw"),
        ("staging", "清洗层 Staging"),
        ("intermediate", "明细关联层 Intermediate"),
        ("marts", "业务集市层 Marts"),
        ("metric", "认证指标层 Metrics"),
        ("other", "字段 / 其他"),
    ]

    lines = ["flowchart LR"]
    for key, title in layer_titles:
        items = groups[key]
        if not items:
            continue
        lines.append(f'    subgraph {key}["{title}"]')
        for n in items:
            nid = _mermaid_node_id(n)
            safe_lbl = n.replace('"', "'")
            lines.append(f'        {nid}["{safe_lbl}"]')
        lines.append("    end")

    lines.extend(edge_lines)
    tid = _mermaid_node_id(target)
    lines.append(f"    style {tid} fill:#1F6FEB,stroke:#0D419D,color:#FFFFFF,stroke-width:2px")
    return "\n".join(lines)


def render_mini_plotly_from_rows(rows: list[dict[str, Any]], title: str, height: int = 210) -> None:
    """Render a compact Plotly bar chart (or table fallback) from query result rows."""
    if not rows:
        return
    df_r = pd.DataFrame(rows)
    if len(df_r.columns) < 2:
        st.dataframe(df_r.head(6), use_container_width=True, hide_index=True)
        return
    num_cols = df_r.select_dtypes(include="number").columns.tolist()
    if not num_cols:
        st.dataframe(df_r.head(6), use_container_width=True, hide_index=True)
        return
    fig = px.bar(
        df_r.head(10),
        x=df_r.columns[0],
        y=num_cols[0],
        title=title,
    )
    fig.update_layout(height=height, margin=dict(l=10, r=10, t=32, b=10), showlegend=False)
    st.plotly_chart(fig, use_container_width=True)
