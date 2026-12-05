"""MCP warehouse client adapter and end-to-end data agent orchestration."""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx
from openai import OpenAI

import agent.attribution  # noqa: F401 - registers generic attribution handler into mcp_server.attribution
from agent.disambiguator import DisambiguationResult, MetricDisambiguator
from mcp_server.config import WarehouseConfig, load_config
from mcp_server.retry_engine import execute_with_retry
from mcp_server.server import create_server

# Hook signature: (stage, payload_dict) -> str | dict[str, Any]
# stage is one of: "generate_sql", "repair_sql", "summarize"
OfflineLLMHook = Callable[[str, dict[str, Any]], str | dict[str, Any]]


@dataclass
class LLMConfig:
    """OpenAI-compatible LLM configuration loaded from environment variables."""

    api_key: str | None = field(default=None, repr=False)
    base_url: str | None = None
    model: str = "gpt-4o-mini"
    provider: str = "offline"
    temperature: float = 0.0

    @classmethod
    def from_env(
        cls,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
    ) -> "LLMConfig":
        resolved_key = api_key
        resolved_base = base_url or os.environ.get("OPENAI_BASE_URL")
        resolved_model = model or os.environ.get("OPENAI_MODEL") or os.environ.get("LLM_MODEL")
        provider = "offline"

        if not resolved_key:
            if os.environ.get("COMMAND_CODE_API_KEY"):
                resolved_key = os.environ["COMMAND_CODE_API_KEY"]
                provider = "command_code"
                resolved_base = (
                    resolved_base
                    or os.environ.get("COMMAND_CODE_BASE_URL")
                    or "https://api.commandcode.ai/provider/v1"
                )
                resolved_model = (
                    model
                    or os.environ.get("COMMAND_CODE_MODEL")
                    or os.environ.get("OPENAI_MODEL")
                    or os.environ.get("LLM_MODEL")
                )
            elif os.environ.get("OPENAI_API_KEY"):
                resolved_key = os.environ["OPENAI_API_KEY"]
                provider = "openai"
            elif os.environ.get("DEEPSEEK_API_KEY"):
                resolved_key = os.environ["DEEPSEEK_API_KEY"]
                provider = "deepseek"
                resolved_base = resolved_base or os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com/v1"
                resolved_model = resolved_model or "deepseek-chat"
            elif os.environ.get("DASHSCOPE_API_KEY"):
                resolved_key = os.environ["DASHSCOPE_API_KEY"]
                provider = "dashscope"
                resolved_base = (
                    resolved_base
                    or os.environ.get("DASHSCOPE_BASE_URL")
                    or "https://dashscope.aliyuncs.com/compatible-mode/v1"
                )
                resolved_model = resolved_model or "qwen-plus"
        else:
            provider = "custom"

        return cls(
            api_key=resolved_key,
            base_url=resolved_base,
            model=resolved_model or "gpt-4o-mini",
            provider=provider,
        )

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_key.strip())


def redact_secrets(text: str, secrets: list[str | None] | None = None) -> str:
    """Mask API keys and Bearer tokens so secrets never leak into UI or logs."""
    out = text or ""
    for sec in secrets or []:
        if sec and sec.strip():
            out = out.replace(sec.strip(), "[REDACTED]")
    out = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{6,}", r"\1[REDACTED]", out)
    out = re.sub(r"\bsk-[A-Za-z0-9_\-]{6,}", "[REDACTED]", out)
    return out


def fetch_available_models(
    llm_config: LLMConfig,
    timeout: float = 10.0,
) -> tuple[list[str], str | None]:
    """Fetch available model IDs from an OpenAI-compatible `/models` endpoint."""
    if not llm_config.is_configured:
        return [], "请先在 .env 或侧边栏配置 API Key"

    base = (llm_config.base_url or "https://api.openai.com/v1").rstrip("/")
    url = f"{base}/models"
    headers = {"Authorization": f"Bearer {llm_config.api_key.strip()}"}

    try:
        resp = httpx.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        payload = resp.json()
    except httpx.HTTPStatusError as exc:
        return [], redact_secrets(
            f"模型列表请求失败 (HTTP {exc.response.status_code})",
            [llm_config.api_key],
        )
    except Exception as exc:
        return [], redact_secrets(
            f"模型列表请求异常: {type(exc).__name__}",
            [llm_config.api_key],
        )

    raw_items: list[Any] = []
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        raw_items = payload["data"]
    elif isinstance(payload, list):
        raw_items = payload

    models: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        mid = item.get("id") if isinstance(item, dict) else (str(item) if isinstance(item, str) else None)
        if mid and mid not in seen:
            seen.add(mid)
            models.append(mid)

    if not models:
        return [], "接口返回成功，但未解析到可用模型列表"
    return sorted(models), None


def save_default_model(model_name: str, env_path: Path | None = None) -> str:
    """Safely persist COMMAND_CODE_MODEL to .env without touching or exposing secrets."""
    cleaned = model_name.strip()
    if not cleaned:
        raise ValueError("Model name cannot be empty.")

    os.environ["COMMAND_CODE_MODEL"] = cleaned
    os.environ["OPENAI_MODEL"] = cleaned

    target = env_path or (Path(__file__).resolve().parent.parent / ".env")
    lines: list[str] = []
    if target.exists():
        lines = target.read_text(encoding="utf-8").splitlines()

    updated = False
    new_lines: list[str] = []
    for line in lines:
        if line.strip().startswith("COMMAND_CODE_MODEL="):
            new_lines.append(f"COMMAND_CODE_MODEL={cleaned}")
            updated = True
        else:
            new_lines.append(line)
    if not updated:
        new_lines.append(f"COMMAND_CODE_MODEL={cleaned}")

    target.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return cleaned


class MCPWarehouseAdapter:
    """Protocol adapter connecting to mcp_server/server.py via FastMCP."""

    def __init__(self, config: WarehouseConfig | None = None) -> None:
        self.config = config or load_config()
        self._mcp = create_server(self.config)

    def call_tool(self, tool_name: str, **kwargs: Any) -> dict[str, Any]:
        """Invoke a registered MCP tool on the FastMCP server."""
        async def _invoke() -> Any:
            from fastmcp import Client

            async with Client(self._mcp) as client:
                result = await client.call_tool(tool_name, kwargs)
                # fastmcp >= 2.0 returns CallToolResult with .data or .content
                if hasattr(result, "data") and isinstance(result.data, dict):
                    return result.data
                if hasattr(result, "content") and result.content:
                    first = result.content[0]
                    text = getattr(first, "text", None)
                    if text:
                        try:
                            parsed = json.loads(text)
                            if isinstance(parsed, dict):
                                return parsed
                        except json.JSONDecodeError:
                            return {"text": text}
                if isinstance(result, dict):
                    return result
                return {"result": result}

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            # Fallback if called inside an active event loop (e.g. async web/test context)
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(lambda: asyncio.run(_invoke())).result()
        return asyncio.run(_invoke())

    def search_metrics(self, query: str = "", limit: int = 10) -> dict[str, Any]:
        return self.call_tool("search_metrics", query=query, limit=limit)

    def get_schema_and_joins(self, table_names: list[str] | None = None) -> dict[str, Any]:
        return self.call_tool("get_schema_and_joins", table_names=table_names)

    def execute_safe_query(self, sql: str, allow_empty: bool = True) -> dict[str, Any]:
        return self.call_tool("execute_safe_query", sql=sql, allow_empty=allow_empty)

    def analyze_lineage_impact(
        self,
        target: str,
        direction: str = "both",
        max_depth: int = 5,
    ) -> dict[str, Any]:
        return self.call_tool(
            "analyze_lineage_impact",
            target=target,
            direction=direction,
            max_depth=max_depth,
        )

    def get_quality_report(
        self,
        table_name: str | None = None,
        status_filter: str | None = None,
    ) -> dict[str, Any]:
        return self.call_tool(
            "get_quality_report",
            table_name=table_name,
            status_filter=status_filter,
        )

    def run_attribution(
        self,
        metric_name: str,
        baseline_period: str,
        target_period: str,
        dimensions: list[str] | None = None,
        date_column: str | None = None,
        top_k: int = 5,
    ) -> dict[str, Any]:
        return self.call_tool(
            "run_attribution",
            metric_name=metric_name,
            baseline_period=baseline_period,
            target_period=target_period,
            dimensions=dimensions,
            date_column=date_column,
            top_k=top_k,
        )


def _load_default_evolution_store(config: WarehouseConfig) -> Any | None:
    try:
        from mcp_server.evolution_store import EvolutionStore

        return EvolutionStore(config=config)
    except Exception:
        return None


def _query_evolution_context(evolution_store: Any | None, question: str) -> dict[str, list[dict[str, Any]]]:
    """Retrieve term memories, table pitfalls, and high-score examples from evolution_store."""
    ctx: dict[str, list[dict[str, Any]]] = {
        "terms": [],
        "pitfalls": [],
        "examples": [],
    }
    if evolution_store is None:
        return ctx

    if hasattr(evolution_store, "get_prompt_context"):
        res = evolution_store.get_prompt_context(query=question)
        if isinstance(res, dict):
            ctx["terms"] = list(res.get("terminology", res.get("terms", [])))
            ctx["pitfalls"] = list(res.get("pitfalls", []))
            ctx["examples"] = list(res.get("few_shots", res.get("examples", [])))
            return ctx

    for method_name in ("retrieve_context", "get_relevant_context"):
        if hasattr(evolution_store, method_name):
            res = getattr(evolution_store, method_name)(question)
            if isinstance(res, dict):
                ctx["terms"] = list(res.get("terms", res.get("term_memories", [])))
                ctx["pitfalls"] = list(res.get("pitfalls", res.get("table_pitfalls", [])))
                ctx["examples"] = list(res.get("examples", res.get("few_shot_examples", [])))
                return ctx

    for method_name in ("search_terms", "list_terms", "get_terms"):
        if hasattr(evolution_store, method_name):
            fn = getattr(evolution_store, method_name)
            try:
                ctx["terms"] = list(fn(question))
            except TypeError:
                ctx["terms"] = list(fn())
            break

    for method_name in ("search_pitfalls", "list_pitfalls", "get_pitfalls"):
        if hasattr(evolution_store, method_name):
            fn = getattr(evolution_store, method_name)
            try:
                ctx["pitfalls"] = list(fn(question))
            except TypeError:
                ctx["pitfalls"] = list(fn())
            break

    for method_name in ("search_examples", "list_examples", "get_examples"):
        if hasattr(evolution_store, method_name):
            fn = getattr(evolution_store, method_name)
            try:
                ctx["examples"] = list(fn(question))
            except TypeError:
                ctx["examples"] = list(fn())
            break

    return ctx


def _strip_sql_fences(text: str) -> str:
    cleaned = text.strip()
    match = re.search(r"```(?:sql)?\s*(.*?)```", cleaned, flags=re.IGNORECASE | re.DOTALL)
    if match:
        return match.group(1).strip()
    return cleaned


def _detect_intent(question: str) -> str:
    q = question.lower()
    if any(k in q for k in ("归因", "为什么", "异动", "变化原因", "拆解", "attribution", "driver")):
        return "attribution"
    if any(k in q for k in ("血缘", "上游", "下游", "影响范围", "lineage", "impact")):
        return "lineage"
    if any(k in q for k in ("质量报告", "数据质量", "断言", "quality", "异常测试")):
        return "quality"
    return "query"


@dataclass
class AgentTurnResult:
    """Structured output of one agent orchestration turn."""

    status: str
    intent: str
    question: str
    answer: str
    sql: str | None = None
    columns: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    row_count: int = 0
    metrics_matched: list[dict[str, Any]] = field(default_factory=list)
    tables_recalled: list[str] = field(default_factory=list)
    evolution_context: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    disambiguation: DisambiguationResult | None = None
    attribution: dict[str, Any] | None = None
    attempts_used: int = 0
    trace: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "intent": self.intent,
            "question": self.question,
            "answer": self.answer,
            "sql": self.sql,
            "columns": self.columns,
            "rows": self.rows,
            "row_count": self.row_count,
            "metrics_matched": self.metrics_matched,
            "tables_recalled": self.tables_recalled,
            "evolution_context": self.evolution_context,
            "disambiguation": self.disambiguation.to_dict() if self.disambiguation else None,
            "attribution": self.attribution,
            "attempts_used": self.attempts_used,
            "trace": self.trace,
            "error": self.error,
        }


class DataAgentClient:
    """End-to-end data agent orchestrating MCP tools, disambiguation, evolution memory, and LLM."""

    def __init__(
        self,
        config: WarehouseConfig | None = None,
        *,
        llm_config: LLMConfig | None = None,
        llm_hook: OfflineLLMHook | None = None,
        mcp_adapter: MCPWarehouseAdapter | None = None,
        evolution_store: Any | None = None,
        disambiguator: MetricDisambiguator | None = None,
    ) -> None:
        self.config = config or load_config()
        self.llm_config = llm_config or LLMConfig.from_env()
        self.llm_hook = llm_hook
        self.mcp = mcp_adapter or MCPWarehouseAdapter(self.config)
        self.evolution_store = (
            evolution_store if evolution_store is not None else _load_default_evolution_store(self.config)
        )
        self.disambiguator = disambiguator or MetricDisambiguator()
        self._openai_client: OpenAI | None = None

    def _get_openai_client(self) -> OpenAI:
        if self._openai_client is None:
            if not self.llm_config.is_configured:
                raise RuntimeError(
                    "No OpenAI-compatible API key configured (OPENAI_API_KEY / DEEPSEEK_API_KEY / DASHSCOPE_API_KEY) "
                    "and no offline llm_hook provided."
                )
            self._openai_client = OpenAI(
                api_key=self.llm_config.api_key,
                base_url=self.llm_config.base_url,
            )
        return self._openai_client

    def _invoke_llm(self, stage: str, payload: dict[str, Any], system_prompt: str, user_prompt: str) -> str:
        if self.llm_hook is not None:
            hook_out = self.llm_hook(stage, payload)
            if isinstance(hook_out, dict):
                return str(hook_out.get("sql") or hook_out.get("answer") or json.dumps(hook_out, ensure_ascii=False))
            return str(hook_out)

        client = self._get_openai_client()
        try:
            resp = client.chat.completions.create(
                model=self.llm_config.model,
                temperature=self.llm_config.temperature,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            )
            return resp.choices[0].message.content or ""
        except Exception as exc:
            raise RuntimeError(redact_secrets(str(exc), [self.llm_config.api_key])) from None

    def ask(
        self,
        question: str,
        *,
        pending_disambiguation: DisambiguationResult | None = None,
        clarification_reply: str | None = None,
        remember_term: bool = False,
        treat_empty_as_anomaly: bool = False,
        attribution_params: dict[str, Any] | None = None,
    ) -> AgentTurnResult:
        """Run full orchestration: understand -> evolution -> metrics -> disambiguate -> schema -> safe query -> answer."""
        intent = _detect_intent(question)

        # 1. Inject evolution_store term memories, pitfalls, and high-score examples
        evo_ctx = _query_evolution_context(self.evolution_store, question)

        # 2. Search metrics from semantic dictionary (with full-sentence fallback matching)
        metrics_resp = self.mcp.search_metrics(query=question, limit=10)
        matched_metrics: list[dict[str, Any]] = list(metrics_resp.get("metrics", []))
        if not matched_metrics:
            all_metrics = self.mcp.search_metrics(query="", limit=100).get("metrics", [])
            q_lower = question.lower()
            for m in all_metrics:
                tokens = [
                    str(m.get("name", "")),
                    str(m.get("display_name", "")),
                    str(m.get("ambiguity_group", "")),
                    *[str(s) for s in m.get("synonyms", [])],
                ]
                if any(tok and tok.lower() in q_lower for tok in tokens):
                    matched_metrics.append(m)

        # 3. Disambiguation (or resolve pending clarification)
        effective_question = question
        resolved_metric_name: str | None = None
        if intent == "attribution" and attribution_params and attribution_params.get("metric_name"):
            resolved_metric_name = str(attribution_params["metric_name"])
        elif pending_disambiguation is not None and clarification_reply is not None:
            chosen = self.disambiguator.resolve_clarification(
                pending_disambiguation,
                clarification_reply,
                evolution_store=self.evolution_store,
                remember_term=remember_term,
            )
            if chosen is None:
                return AgentTurnResult(
                    status="needs_clarification",
                    intent=intent,
                    question=question,
                    answer=pending_disambiguation.clarification_question or "请重新选择有效口径。",
                    metrics_matched=matched_metrics,
                    evolution_context=evo_ctx,
                    disambiguation=pending_disambiguation,
                )
            resolved_metric_name = chosen.metric_name
            effective_question = f"{question}（已确认口径：{chosen.display_name} / {chosen.metric_name}）"
            # Re-fetch metric metadata if available
            refined = self.mcp.search_metrics(query=chosen.metric_name, limit=5).get("metrics", [])
            if refined:
                matched_metrics = refined
        else:
            disamb = self.disambiguator.analyze(
                question,
                candidate_metrics=matched_metrics,
                resolved_memories=evo_ctx["terms"],
            )
            if disamb.needs_clarification:
                return AgentTurnResult(
                    status="needs_clarification",
                    intent=intent,
                    question=question,
                    answer=disamb.clarification_question or "请确认指标口径。",
                    metrics_matched=matched_metrics,
                    evolution_context=evo_ctx,
                    disambiguation=disamb,
                )
            resolved_metric_name = disamb.resolved_metric

        # 4. Handle direct attribution intent if structured params or periods are provided
        if intent == "attribution" and attribution_params:
            attr_metric = attribution_params.get("metric_name") or resolved_metric_name
            if attr_metric and attribution_params.get("baseline_period") and attribution_params.get("target_period"):
                attr_res = self.mcp.run_attribution(
                    metric_name=attr_metric,
                    baseline_period=attribution_params["baseline_period"],
                    target_period=attribution_params["target_period"],
                    dimensions=attribution_params.get("dimensions"),
                    date_column=attribution_params.get("date_column"),
                    top_k=int(attribution_params.get("top_k", 5)),
                )
                return AgentTurnResult(
                    status="ok" if attr_res.get("status") == "ok" else "error",
                    intent="attribution",
                    question=effective_question,
                    answer=attr_res.get("conclusion") or attr_res.get("error") or "归因分析完成。",
                    metrics_matched=matched_metrics,
                    evolution_context=evo_ctx,
                    attribution=attr_res,
                    error=attr_res.get("error"),
                )

        # 5. Recall schema, joins, and granularity rules
        hinted_tables = [m["base_table"] for m in matched_metrics if m.get("base_table")]
        schema_info = self.mcp.get_schema_and_joins(table_names=hinted_tables or None)
        if not schema_info.get("tables") and hinted_tables:
            schema_info = self.mcp.get_schema_and_joins(table_names=None)
        tables_recalled = list((schema_info.get("tables") or {}).keys())

        # 6. Generate initial SQL
        gen_payload = {
            "question": effective_question,
            "intent": intent,
            "resolved_metric": resolved_metric_name,
            "metrics": matched_metrics,
            "schema": schema_info,
            "evolution_context": evo_ctx,
        }
        sys_prompt = (
            "You are a senior DuckDB SQL analyst. Generate a single read-only DuckDB SELECT or WITH query. "
            "Respect granularity rules and avoid unaggregated many-to-many joins. Return ONLY SQL."
        )
        user_prompt = json.dumps(gen_payload, ensure_ascii=False, indent=2)
        raw_sql = self._invoke_llm("generate_sql", gen_payload, sys_prompt, user_prompt)
        initial_sql = _strip_sql_fences(raw_sql)

        # 7. Execute with guardrails & bounded retry
        def _regenerate(correction_prompt: str, attempt_num: int, diagnostics: dict[str, Any]) -> str:
            repair_payload = {
                "question": effective_question,
                "attempt": attempt_num,
                "correction_prompt": correction_prompt,
                "diagnostics": diagnostics,
                "evolution_context": evo_ctx,
            }
            repair_sys = (
                "Fix the DuckDB SELECT query based on the diagnostic feedback, valid schema, "
                "date ranges, and enum values. Return ONLY SQL."
            )
            fixed = self._invoke_llm("repair_sql", repair_payload, repair_sys, correction_prompt)
            return _strip_sql_fences(fixed)

        exec_res = execute_with_retry(
            sql=initial_sql,
            config=self.config,
            regenerate_fn=_regenerate,
            treat_empty_as_anomaly=treat_empty_as_anomaly,
            max_retries=self.config.max_retries,
        )

        if not exec_res.get("success"):
            return AgentTurnResult(
                status="error",
                intent=intent,
                question=effective_question,
                answer=f"查询执行失败：{exec_res.get('error', '未知错误')}",
                sql=initial_sql,
                metrics_matched=matched_metrics,
                tables_recalled=tables_recalled,
                evolution_context=evo_ctx,
                attempts_used=int(exec_res.get("attempts_used", 0)),
                trace=list(exec_res.get("trace", [])),
                error=exec_res.get("error"),
            )

        # 8. Summarize structured answer
        rows = list(exec_res.get("rows", []))
        columns = list(exec_res.get("columns", []))
        final_sql = exec_res.get("rewritten_sql") or initial_sql
        sum_payload = {
            "question": effective_question,
            "sql": final_sql,
            "columns": columns,
            "rows": rows[:20],
            "row_count": exec_res.get("row_count", len(rows)),
        }
        if self.llm_hook is not None or self.llm_config.is_configured:
            answer_text = self._invoke_llm(
                "summarize",
                sum_payload,
                "Summarize the query results concisely in Chinese based strictly on the observed rows.",
                json.dumps(sum_payload, ensure_ascii=False, indent=2),
            )
        else:
            answer_text = f"查询成功，共返回 {len(rows)} 行数据。"

        return AgentTurnResult(
            status="ok",
            intent=intent,
            question=effective_question,
            answer=answer_text.strip(),
            sql=final_sql,
            columns=columns,
            rows=rows,
            row_count=int(exec_res.get("row_count", len(rows))),
            metrics_matched=matched_metrics,
            tables_recalled=tables_recalled,
            evolution_context=evo_ctx,
            attempts_used=int(exec_res.get("attempts_used", 1)),
            trace=list(exec_res.get("trace", [])),
        )
