"""Power BI style zero-flicker static SVG Decomposition Tree component for Streamlit."""

from __future__ import annotations

from typing import Any, Callable

import streamlit as st

from agent.client import DataAgentClient
from web.data_access import (
    BRAZIL_STATE_NAMES,
    build_metric_tree_by_domain,
    get_certified_metrics_snapshot,
    get_state_geo_overview,
)


def is_dark_theme() -> bool:
    """Detect active Streamlit theme (Dark vs Light) via native st.context.theme."""
    try:
        t_type = getattr(getattr(st.context, "theme", None), "type", None)
        if isinstance(t_type, str):
            return t_type.lower() == "dark"
    except Exception:
        pass
    return False


def build_pbi_decomposition_svg(
    l0_node: dict[str, Any],
    l1_nodes: list[dict[str, Any]],
    l2_nodes: list[dict[str, Any]],
    expanded_l1_name: str | None,
    *,
    is_dark: bool = False,
) -> str:
    """Render a high-contrast, zero-flicker horizontal 3-column SVG Bezier decomposition tree."""
    palette = (
        {
            "svg_bg": "#0F172A",
            "svg_border": "#334155",
            "card_bg": "#1E293B",
            "card_border": "#334155",
            "card_pri_bg": "#172554",
            "card_pri_border": "#38BDF8",
            "txt_main": "#F8FAFC",
            "txt_pri": "#FFFFFF",
            "txt_sub": "#94A3B8",
            "txt_group": "#CBD5E1",
            "track_bg": "#334155",
            "bar_pri": "#38BDF8",
            "bar_sec": "#475569",
            "line_pri": "#38BDF8",
            "line_sec": "#475569",
        }
        if is_dark
        else {
            "svg_bg": "#F8FAFC",
            "svg_border": "#CBD5E1",
            "card_bg": "#FFFFFF",
            "card_border": "#CBD5E1",
            "card_pri_bg": "#EFF6FF",
            "card_pri_border": "#118DFF",
            "txt_main": "#0F172A",
            "txt_pri": "#0F172A",
            "txt_sub": "#64748B",
            "txt_group": "#475569",
            "track_bg": "#E2E8F0",
            "bar_pri": "#118DFF",
            "bar_sec": "#CBD5E1",
            "line_pri": "#118DFF",
            "line_sec": "#CBD5E1",
        }
    )

    id_nodes = [n for n in l1_nodes if n.get("edge_type") == "identity"]
    rel_nodes = [n for n in l1_nodes if n.get("edge_type") != "identity"]
    ordered_l1 = id_nodes + rel_nodes

    w = 940
    nw, nh = 236, 74
    top_pad = 36
    row_gap = 18
    group_gap = 30 if (id_nodes and rel_nodes) else 0

    y1s: list[float] = []
    cur_y = top_pad
    id_header_y = top_pad - 12 if id_nodes else None
    for _ in id_nodes:
        y1s.append(cur_y)
        cur_y += nh + row_gap

    rel_header_y: float | None = None
    if rel_nodes:
        if id_nodes:
            cur_y += group_gap - row_gap + 14
        rel_header_y = cur_y - 12
        for _ in rel_nodes:
            y1s.append(cur_y)
            cur_y += nh + row_gap

    l1_total_h = max(cur_y + 12, 260)
    l2_total_h = max(top_pad + len(l2_nodes) * (nh + row_gap) + 12, 260)
    h = max(l1_total_h, l2_total_h)

    x0, x1, x2 = 20, 330, 650
    y0 = (h - nh) / 2

    def _y_positions(count: int) -> list[float]:
        if count <= 1:
            return [(h - nh) / 2]
        start_y = max(top_pad, (h - (count * nh + (count - 1) * row_gap)) / 2)
        return [start_y + i * (nh + row_gap) for i in range(count)]

    y2s = _y_positions(len(l2_nodes))

    def _esc(val: Any) -> str:
        return str(val).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def _draw_card(
        x: float,
        y: float,
        title: str,
        val: str,
        sub: str,
        pct: float,
        is_pri: bool,
        sign: str = "",
    ) -> str:
        bc = palette["bar_pri"] if is_pri else palette["bar_sec"]
        stroke = palette["card_pri_border"] if is_pri else palette["card_border"]
        bg = palette["card_pri_bg"] if is_pri else palette["card_bg"]
        title_c = palette["txt_pri"] if is_pri else palette["txt_main"]
        val_c = palette["txt_pri"] if is_pri else palette["txt_main"]
        sub_c = palette["txt_sub"]
        sw = 2 if is_pri else 1
        bar_w = max(8.0, min(nw - 24, (nw - 24) * min(100.0, abs(pct)) / 100.0))
        sign_svg = (
            f'<circle cx="{x + nw}" cy="{y + nh/2}" r="10" fill="{palette["card_bg"]}" stroke="{stroke}" stroke-width="1.5"/>'
            f'<text x="{x + nw}" y="{y + nh/2 + 4}" text-anchor="middle" font-size="12" font-weight="700" fill="{val_c}">{sign}</text>'
            if sign
            else ""
        )
        return (
            f'<g><rect x="{x}" y="{y}" width="{nw}" height="{nh}" rx="10" fill="{bg}" stroke="{stroke}" stroke-width="{sw}"/>'
            f'<text x="{x + 12}" y="{y + 20}" font-size="11.5" font-weight="600" fill="{title_c}">{_esc(title)}</text>'
            f'<text x="{x + 12}" y="{y + 41}" font-size="13.5" font-weight="700" fill="{val_c}">{_esc(val)}</text>'
            f'<text x="{x + nw - 12}" y="{y + 41}" text-anchor="end" font-size="10.5" fill="{sub_c}">{_esc(sub)}</text>'
            f'<rect x="{x + 12}" y="{y + 54}" width="{nw - 24}" height="7" rx="3.5" fill="{palette["track_bg"]}"/>'
            f'<rect x="{x + 12}" y="{y + 54}" width="{bar_w:.1f}" height="7" rx="3.5" fill="{bc}"/>'
            f'{sign_svg}</g>'
        )

    parts = [
        f'<svg viewBox="0 0 {w} {h}" width="100%" '
        f'style="display:block;background:{palette["svg_bg"]};border-radius:12px;border:1px solid {palette["svg_border"]};">'
    ]

    if id_header_y is not None:
        parts.append(
            f'<text x="{x1}" y="{id_header_y}" font-size="11" font-weight="700" fill="{palette["txt_group"]}">'
            f'成交额构成（量 × 价）</text>'
        )
    if rel_header_y is not None:
        parts.append(
            f'<text x="{x1}" y="{rel_header_y}" font-size="11" font-weight="700" fill="{palette["txt_group"]}">'
            f'关联指标</text>'
        )
    if l2_nodes:
        parts.append(
            f'<text x="{x2}" y="{y2s[0] - 12}" font-size="11" font-weight="700" fill="{palette["txt_group"]}">'
            f'核心影响维度切片</text>'
        )

    l1_anchor_y: dict[str, float] = {}
    for idx, n1 in enumerate(ordered_l1):
        y1 = y1s[idx]
        l1_anchor_y[n1["name"]] = y1 + nh / 2
        is_pri = bool(n1.get("is_primary"))
        sw = 3.5 if is_pri else 1.5
        sc = palette["line_pri"] if is_pri else palette["line_sec"]
        sx, sy = x0 + nw, y0 + nh / 2
        tx, ty = x1, y1 + nh / 2
        cx = (sx + tx) / 2
        parts.append(f'<path d="M {sx} {sy} C {cx} {sy}, {cx} {ty}, {tx} {ty}" fill="none" stroke="{sc}" stroke-width="{sw}"/>')

    if expanded_l1_name and expanded_l1_name in l1_anchor_y and l2_nodes:
        sy = l1_anchor_y[expanded_l1_name]
        sx = x1 + nw
        for idx, n2 in enumerate(l2_nodes):
            y2 = y2s[idx]
            ty = y2 + nh / 2
            cx = (sx + x2) / 2
            is_pri = bool(n2.get("is_primary"))
            sw = 3.5 if is_pri else 1.5
            sc = palette["line_pri"] if is_pri else palette["line_sec"]
            parts.append(f'<path d="M {sx} {sy} C {cx} {sy}, {cx} {ty}, {x2} {ty}" fill="none" stroke="{sc}" stroke-width="{sw}"/>')

    parts.append(_draw_card(x0, y0, l0_node["display_name"], l0_node["value_str"], l0_node["delta_str"], 100.0, True, "−"))
    for idx, n1 in enumerate(ordered_l1):
        sign = "−" if n1["name"] == expanded_l1_name else "+"
        parts.append(_draw_card(x1, y1s[idx], n1["display_name"], n1["value_str"], n1["sub_str"], n1["pct"], bool(n1["is_primary"]), sign))
    for idx, n2 in enumerate(l2_nodes):
        parts.append(_draw_card(x2, y2s[idx], n2["label"], n2["val_str"], n2["sub_str"], n2["pct"], bool(n2["is_primary"]), ""))

    parts.append("</svg>")
    return "".join(parts)


@st.fragment
def render_metric_tree_fragment(
    db_path: str,
    semantic_dict_path: str,
    target_period: str,
    base_period: str,
    chat_page: str,
    navigate_fn: Callable[[str], None],
    *,
    agent: DataAgentClient | None = None,
    key_prefix: str = "dialog",
) -> None:
    """Power BI Decomposition Tree with Domain -> Target Metric -> Dimension -> AI Auto-Trace controls."""
    snapshots = get_certified_metrics_snapshot(db_path, semantic_dict_path, target_period, base_period)
    tree_by_domain = build_metric_tree_by_domain(snapshots)
    if not tree_by_domain:
        st.info("暂未加载到官方认证指标树。")
        return

    domains = list(tree_by_domain.keys())
    c_dom, c_met, c_dim, c_ai = st.columns([2.5, 2.5, 2.5, 2.5])

    active_domain = c_dom.selectbox(
        "业务领域",
        options=domains,
        index=0,
        key=f"pbi_tree_domain_{key_prefix}",
    ) or domains[0]

    domain_metrics = [m for m in snapshots.values() if m.get("domain") == active_domain]
    domain_metrics.sort(key=lambda x: (x.get("level", 1), x["name"]))
    metric_opts = [m["name"] for m in domain_metrics]
    metric_disp_map = {m["name"]: m["display_name"] for m in domain_metrics}
    if not metric_opts:
        return

    chosen_root_name = c_met.selectbox(
        "目标分解指标",
        options=metric_opts,
        index=0,
        format_func=lambda k: metric_disp_map.get(k, k),
        key=f"pbi_tree_metric_{key_prefix}_{active_domain}",
    ) or metric_opts[0]

    dim_choices = {
        "customer_state": "买家所在州",
        "primary_product_category_en": "一级商品类目",
        "primary_payment_type": "支付方式",
    }
    picked_dim = c_dim.selectbox(
        "下钻维度",
        options=list(dim_choices.keys()),
        format_func=lambda k: dim_choices[k],
        key=f"pbi_tree_dim_{key_prefix}",
    )

    root = dict(snapshots[chosen_root_name])
    direct_children = [m for m in snapshots.values() if m.get("parent_metric") == chosen_root_name]
    if not direct_children:
        direct_children = [m for m in domain_metrics if m["name"] != chosen_root_name][:3]

    lmdi_share_map: dict[str, float] = {}
    attr_cache: dict[str, Any] | None = None
    if agent is not None:
        try:
            attr_cache = agent.mcp.run_attribution(
                metric_name=root["name"],
                baseline_period=base_period,
                target_period=target_period,
                dimensions=[picked_dim],
                top_k=4,
            )
            lmdi_info = (attr_cache or {}).get("identity_decomposition") or {}
            for fac in lmdi_info.get("factors") or []:
                lmdi_share_map[str(fac["name"])] = abs(float(fac.get("contribution_share_pct") or 0.0))
        except Exception:
            attr_cache = None

    l1_nodes: list[dict[str, Any]] = []
    for ch in direct_children[:4]:
        share = lmdi_share_map.get(ch["name"])
        if share is None:
            share = min(100.0, abs(float(ch.get("rel_pct") or 0.0)) * 100.0 * 2.5)
        sub_txt = f"贡献 {share:.1f}%" if ch["name"] in lmdi_share_map else f"{ch.get('delta_str', '')}"
        l1_nodes.append(
            {
                "name": ch["name"],
                "display_name": ch["display_name"],
                "value_str": ch["value_str"],
                "sub_str": sub_txt,
                "pct": share if share > 0 else 15.0,
                "edge_type": ch.get("edge_type", "driver") if ch.get("parent_metric") == chosen_root_name else "driver",
                "is_primary": False,
            }
        )

    if not l1_nodes:
        l1_nodes.append(
            {
                "name": root["name"],
                "display_name": root["display_name"],
                "value_str": root["value_str"],
                "sub_str": root["delta_str"],
                "pct": 100.0,
                "edge_type": "identity",
                "is_primary": True,
            }
        )

    top_l1 = max(l1_nodes, key=lambda x: x["pct"])

    with c_ai:
        st.write("")
        if st.button("💡 AI 自动追踪最大驱动路径", key=f"pbi_ai_trace_btn_{key_prefix}", use_container_width=True):
            st.session_state.pbi_expanded_l1 = top_l1["name"]
            st.session_state.pbi_ai_trace_active = True

    expanded_l1 = st.session_state.get("pbi_expanded_l1")
    if expanded_l1 not in {n["name"] for n in l1_nodes}:
        expanded_l1 = top_l1["name"]
        st.session_state.pbi_expanded_l1 = expanded_l1

    for n1 in l1_nodes:
        n1["is_primary"] = n1["name"] == expanded_l1

    l2_nodes: list[dict[str, Any]] = []
    if attr_cache and attr_cache.get("status") == "ok":
        slices_src = (attr_cache.get("adtributor_drivers") or attr_cache.get("dimension_drivers") or {}).get(picked_dim) or []
        for s_idx, sl in enumerate(slices_src[:4]):
            val_code = str(sl.get("value", "-"))
            lbl = (
                f"{val_code} · {BRAZIL_STATE_NAMES[val_code]}"
                if picked_dim == "customer_state" and val_code in BRAZIL_STATE_NAMES
                else val_code
            )
            ep_pct = float(sl.get("explanatory_power") or 0.0) * 100.0
            if ep_pct <= 0 and sl.get("contribution_pct") is not None:
                ep_pct = min(100.0, abs(float(sl["contribution_pct"])))
            tgt_v = sl.get("target") if "target" in sl else sl.get("target_ratio")
            val_str = f"{float(tgt_v):,.1f}" if tgt_v is not None else "-"
            l2_nodes.append(
                {
                    "code": val_code,
                    "label": lbl[:22],
                    "val_str": val_str,
                    "sub_str": f"解释力 {ep_pct:.1f}%",
                    "pct": ep_pct if ep_pct > 0 else 12.0,
                    "is_primary": s_idx == 0,
                }
            )

    if not l2_nodes:
        geo_fb = get_state_geo_overview(db_path, "month", target_period)
        if not geo_fb.empty:
            tot_g = float(geo_fb["delivered_gmv"].sum()) or 1.0
            for _, row in geo_fb.head(4).iterrows():
                sc = str(row["state_code"])
                sh = float(row["delivered_gmv"]) / tot_g * 100.0
                l2_nodes.append(
                    {
                        "code": sc,
                        "label": f"{sc} · {row['state_name']}",
                        "val_str": f"R$ {float(row['delivered_gmv']):,.0f}",
                        "sub_str": f"占比 {sh:.1f}%",
                        "pct": sh,
                        "is_primary": len(l2_nodes) == 0,
                    }
                )

    l1_active_obj = next((n for n in l1_nodes if n["name"] == expanded_l1), l1_nodes[0])
    l2_top_str = f" → **{l2_nodes[0]['label']}**（{l2_nodes[0]['sub_str']}）" if l2_nodes else ""
    st.markdown(
        f":blue-badge[主驱动路径] **{root['display_name']}**（{root['value_str']}） "
        f"→ **{l1_active_obj['display_name']}**（{l1_active_obj['sub_str']}）{l2_top_str}"
    )

    st.markdown(
        build_pbi_decomposition_svg(root, l1_nodes, l2_nodes, expanded_l1, is_dark=is_dark_theme()),
        unsafe_allow_html=True,
    )

    f_l, f_r = st.columns([3.4, 1.8])
    with f_l:
        l1_map = {n["name"]: f"{'−' if n['name'] == expanded_l1 else '+'} {n['display_name']} ({n['sub_str']})" for n in l1_nodes}
        picked_l1 = st.pills(
            "切换展开的分支",
            options=list(l1_map.keys()),
            default=expanded_l1,
            format_func=lambda k: l1_map[k],
            key=f"pbi_l1_pills_{key_prefix}_{active_domain}",
        )
        if picked_l1 and picked_l1 != expanded_l1:
            st.session_state.pbi_expanded_l1 = picked_l1
            st.rerun()
    with f_r:
        st.write("")
        if st.button("🚀 推送高亮路径至问数与归因", key=f"pbi_push_chat_{key_prefix}", use_container_width=True):
            top_slice_code = l2_nodes[0]["code"] if l2_nodes else ""
            st.session_state.pending_attribution_req = {
                "metric_name": root["name"],
                "baseline_period": base_period,
                "target_period": target_period,
                "top_k": 5,
            }
            st.session_state.prefilled_chat_question = (
                f"请沿着主驱动路径【{root['display_name']} → {l1_active_obj['display_name']}】，"
                f"重点分析 {picked_dim}={top_slice_code} 在 {target_period} 的异动原因"
            )
            navigate_fn(chat_page)


@st.dialog("🌳 指标多层归因分解树", width="large")
def render_decomp_tree_dialog(
    db_path: str,
    semantic_dict_path: str,
    target_period: str,
    base_period: str,
    chat_page: str,
    navigate_fn: Callable[[str], None],
    agent: DataAgentClient,
) -> None:
    render_metric_tree_fragment(
        db_path,
        semantic_dict_path,
        target_period,
        base_period,
        chat_page,
        navigate_fn,
        agent=agent,
        key_prefix="dialog",
    )
    if st.button("关闭分解树", key="close_decomp_tree_modal_btn"):
        st.rerun()
