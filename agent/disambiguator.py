"""Multi-caliber metric ambiguity detection and proactive clarification."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class CaliberOption:
    """One candidate caliber presented to the user for disambiguation."""

    index: int
    metric_name: str
    display_name: str
    caliber: str
    description: str
    keywords: list[str] = field(default_factory=list)


@dataclass
class DisambiguationResult:
    """Outcome of ambiguity analysis on a user query."""

    needs_clarification: bool
    ambiguous_term: str | None = None
    clarification_question: str | None = None
    options: list[CaliberOption] = field(default_factory=list)
    resolved_metric: str | None = None
    resolved_caliber: str | None = None
    matched_metrics: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "needs_clarification": self.needs_clarification,
            "ambiguous_term": self.ambiguous_term,
            "clarification_question": self.clarification_question,
            "options": [
                {
                    "index": opt.index,
                    "metric_name": opt.metric_name,
                    "display_name": opt.display_name,
                    "caliber": opt.caliber,
                    "description": opt.description,
                }
                for opt in self.options
            ],
            "resolved_metric": self.resolved_metric,
            "resolved_caliber": self.resolved_caliber,
        }


# Default caliber groups for common multi-caliber business concepts.
# Dynamic candidates from MetricsStore always take precedence when available.
DEFAULT_CALIBER_GROUPS: list[dict[str, Any]] = [
    {
        "concept": "成交额 / GMV",
        "triggers": ["成交额", "gmv", "销售额", "交易额"],
        "options": [
            {
                "metric_name": "gmv_placed",
                "display_name": "下单成交额 (Placed GMV)",
                "caliber": "下单口径",
                "description": "按订单创建/下单时间统计的订单商品与运费总金额（含未支付/后续取消订单）。",
                "keywords": ["下单", "创建", "placed", "提交", "order_purchase"],
            },
            {
                "metric_name": "gmv_paid",
                "display_name": "支付确认成交额 (Paid GMV)",
                "caliber": "支付口径",
                "description": "按实际支付成功金额统计的成交额，排除未支付订单。",
                "keywords": ["支付", "付款", "实付", "paid", "payment"],
            },
            {
                "metric_name": "gmv_delivered",
                "display_name": "实际签收成交额 (Delivered GMV)",
                "caliber": "签收口径",
                "description": "仅统计最终成功签收（delivered）的订单成交额，排除取消和在途订单。",
                "keywords": ["签收", "送达", "妥投", "delivered", "完成"],
            },
        ],
    },
    {
        "concept": "延误率",
        "triggers": ["延误率", "延迟率", "超时率", "延误", "逾期率"],
        "options": [
            {
                "metric_name": "seller_prep_delay_rate",
                "display_name": "商户备货延误率",
                "caliber": "备货/发货延误口径",
                "description": "商户实际交付承运商时间晚于承诺发货截止时间（shipping_limit_date）的订单占比。",
                "keywords": ["备货", "发货", "商户", "揽收", "prep", "dispatch", "shipping_limit"],
            },
            {
                "metric_name": "carrier_delivery_delay_rate",
                "display_name": "干线物流配送延误率",
                "caliber": "物流/签收延误口径",
                "description": "实际签收时间晚于系统预计送达时间（estimated_delivery_date）的订单占比。",
                "keywords": ["物流", "配送", "干线", "签收", "承运", "carrier", "delivery", "transit"],
            },
        ],
    },
]


class MetricDisambiguator:
    """Detects multi-caliber metric ambiguity and resolves user clarifications."""

    def __init__(self, caliber_groups: list[dict[str, Any]] | None = None) -> None:
        self.caliber_groups = caliber_groups if caliber_groups is not None else list(DEFAULT_CALIBER_GROUPS)

    def analyze(
        self,
        user_query: str,
        candidate_metrics: list[dict[str, Any]] | None = None,
        resolved_memories: list[dict[str, Any]] | None = None,
    ) -> DisambiguationResult:
        """Check whether user_query hits a multi-caliber metric without specifying a caliber."""
        query_lower = user_query.lower()

        # Combine query with any active term-memory clarifications already injected
        mem_parts: list[str] = []
        for m in resolved_memories or []:
            payload = m.get("payload") if isinstance(m.get("payload"), dict) else m
            mem_parts.append(
                " ".join(
                    str(payload.get(k, ""))
                    for k in ("term", "alias", "canonical_target", "definition", "description", "caliber", "metric_name")
                )
            )
        memory_text = " ".join(mem_parts).lower()
        combined_lower = f"{query_lower} {memory_text}".strip()

        candidates = candidate_metrics or []

        # 1. Check if candidate_metrics from semantic_dict form a multi-caliber group
        if len(candidates) >= 2:
            # Group by explicit ambiguity_group if present, otherwise treat top candidates
            # that share overlapping synonyms/display_name as a caliber set
            grouped = self._check_dynamic_candidates(query_lower, combined_lower, candidates)
            if grouped is not None:
                return grouped

        # 2. Check configured caliber_groups
        for group in self.caliber_groups:
            triggers = [t.lower() for t in group.get("triggers", [])]
            matched_trigger = next((t for t in triggers if t in query_lower), None)
            if not matched_trigger:
                continue

            raw_opts = group.get("options", [])
            # Check if user or term memory already specified one of the calibers
            matched_opt = self._match_caliber_in_text(combined_lower, raw_opts)
            if matched_opt is not None:
                return DisambiguationResult(
                    needs_clarification=False,
                    ambiguous_term=group["concept"],
                    resolved_metric=matched_opt["metric_name"],
                    resolved_caliber=matched_opt["caliber"],
                    matched_metrics=candidates,
                )

            # Enrich options with any matching metadata from candidate_metrics
            cand_by_name = {str(m.get("name", "")).lower(): m for m in candidates}
            options: list[CaliberOption] = []
            for idx, opt in enumerate(raw_opts, start=1):
                m_meta = cand_by_name.get(opt["metric_name"].lower(), {})
                options.append(
                    CaliberOption(
                        index=idx,
                        metric_name=opt["metric_name"],
                        display_name=m_meta.get("display_name") or opt["display_name"],
                        caliber=opt["caliber"],
                        description=m_meta.get("description") or opt["description"],
                        keywords=list(opt.get("keywords", [])),
                    )
                )

            question = self._format_question(group["concept"], options)
            return DisambiguationResult(
                needs_clarification=True,
                ambiguous_term=group["concept"],
                clarification_question=question,
                options=options,
                matched_metrics=candidates,
            )

        # No ambiguity detected
        resolved_name = candidates[0].get("name") if len(candidates) == 1 else None
        return DisambiguationResult(
            needs_clarification=False,
            resolved_metric=resolved_name,
            matched_metrics=candidates,
        )

    def _check_dynamic_candidates(
        self,
        query_lower: str,
        combined_lower: str,
        candidates: list[dict[str, Any]],
    ) -> DisambiguationResult | None:
        """Detect ambiguity among dynamic MetricsStore candidates sharing an ambiguity_group."""
        by_group: dict[str, list[dict[str, Any]]] = {}
        for m in candidates:
            grp = m.get("ambiguity_group")
            if grp:
                by_group.setdefault(str(grp), []).append(m)

        for grp_name, members in by_group.items():
            if len(members) < 2:
                continue
            # Check if query or memory already specifies one member's name, caliber, or unique keyword
            for m in members:
                m_name = str(m.get("name", "")).lower()
                caliber = str(m.get("caliber", "")).lower()
                caliber_kws = [str(k).lower() for k in m.get("caliber_keywords", [])]
                if m_name and m_name in combined_lower:
                    return DisambiguationResult(
                        needs_clarification=False,
                        ambiguous_term=grp_name,
                        resolved_metric=m.get("name"),
                        resolved_caliber=m.get("caliber"),
                        matched_metrics=members,
                    )
                if caliber and caliber in combined_lower:
                    return DisambiguationResult(
                        needs_clarification=False,
                        ambiguous_term=grp_name,
                        resolved_metric=m.get("name"),
                        resolved_caliber=m.get("caliber"),
                        matched_metrics=members,
                    )
                if any(kw and kw in combined_lower for kw in caliber_kws):
                    return DisambiguationResult(
                        needs_clarification=False,
                        ambiguous_term=grp_name,
                        resolved_metric=m.get("name"),
                        resolved_caliber=m.get("caliber"),
                        matched_metrics=members,
                    )

            options = [
                CaliberOption(
                    index=idx,
                    metric_name=str(m.get("name", "")),
                    display_name=str(m.get("display_name") or m.get("name", "")),
                    caliber=str(m.get("caliber") or m.get("display_name") or m.get("name", "")),
                    description=str(m.get("description") or ""),
                    keywords=[str(k) for k in m.get("caliber_keywords", [])],
                )
                for idx, m in enumerate(members, start=1)
            ]
            return DisambiguationResult(
                needs_clarification=True,
                ambiguous_term=grp_name,
                clarification_question=self._format_question(grp_name, options),
                options=options,
                matched_metrics=members,
            )

        return None

    @staticmethod
    def _match_caliber_in_text(text_lower: str, raw_opts: list[dict[str, Any]]) -> dict[str, Any] | None:
        matched: list[dict[str, Any]] = []
        for opt in raw_opts:
            name = str(opt.get("metric_name", "")).lower()
            caliber = str(opt.get("caliber", "")).lower()
            kws = [str(k).lower() for k in opt.get("keywords", [])]
            if (name and name in text_lower) or (caliber and caliber in text_lower) or any(
                kw in text_lower for kw in kws
            ):
                matched.append(opt)
        return matched[0] if len(matched) == 1 else None

    @staticmethod
    def _format_question(concept: str, options: list[CaliberOption]) -> str:
        lines = [f"您提到的「{concept}」存在多个业务口径，请确认您想查询的具体口径（可回复序号或口径名称）："]
        for opt in options:
            desc = f" — {opt.description}" if opt.description else ""
            lines.append(f"{opt.index}. {opt.display_name}（{opt.caliber}）{desc}")
        return "\n".join(lines)

    def resolve_clarification(
        self,
        disambiguation: DisambiguationResult,
        user_reply: str,
        *,
        evolution_store: Any | None = None,
        remember_term: bool = False,
    ) -> CaliberOption | None:
        """Resolve user's clarification reply into a CaliberOption and optionally save term memory."""
        if not disambiguation.options:
            return None

        reply_clean = user_reply.strip()
        reply_lower = reply_clean.lower()

        selected: CaliberOption | None = None

        # 1. Numeric selection (e.g. "1", "选2", "第2个")
        num_match = re.search(r"(?<!\d)(\d+)(?!\d)", reply_clean)
        if num_match:
            idx = int(num_match.group(1))
            selected = next((o for o in disambiguation.options if o.index == idx), None)

        # 2. Exact metric name or display name or caliber or keyword
        if selected is None:
            for opt in disambiguation.options:
                if (
                    opt.metric_name.lower() in reply_lower
                    or opt.display_name.lower() in reply_lower
                    or opt.caliber.lower() in reply_lower
                    or any(kw.lower() in reply_lower for kw in opt.keywords)
                ):
                    selected = opt
                    break

        if selected is not None and evolution_store is not None:
            should_remember = remember_term or any(
                cue in reply_lower for cue in ("记住", "以后", "默认", "都按", "remember", "default")
            )
            if should_remember and disambiguation.ambiguous_term:
                self._persist_term_memory(
                    evolution_store=evolution_store,
                    term=disambiguation.ambiguous_term,
                    option=selected,
                )

        return selected

    @staticmethod
    def _persist_term_memory(
        evolution_store: Any,
        term: str,
        option: CaliberOption,
    ) -> None:
        """Persist confirmed caliber to evolution_store using whatever API it exposes."""
        definition = f"{option.display_name}（{option.caliber}，对应指标 {option.metric_name}）：{option.description}"
        if hasattr(evolution_store, "remember_terminology"):
            evolution_store.remember_terminology(
                alias=term,
                canonical_target=option.metric_name,
                target_type="metric",
                description=definition,
                confirmed_by_user=True,
            )
        elif hasattr(evolution_store, "add_term_memory"):
            evolution_store.add_term_memory(
                term=term,
                definition=definition,
                metric_name=option.metric_name,
                caliber=option.caliber,
            )
        elif hasattr(evolution_store, "save_term"):
            evolution_store.save_term(term=term, definition=definition)
        elif hasattr(evolution_store, "record_term"):
            evolution_store.record_term(term, definition)
