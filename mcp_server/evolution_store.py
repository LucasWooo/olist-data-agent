"""Self-evolution store for user-confirmed terminology, table pitfalls, and verified few-shot examples."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from mcp_server.config import WarehouseConfig
from mcp_server.guardrails import validate_and_rewrite_sql


class EvolutionValidationError(ValueError):
    """Raised when an evolution entry fails validation (e.g. guardrail check or low score)."""


class EvolutionEntry(BaseModel):
    """A single versioned evolution memory item."""

    entry_id: str
    kind: Literal["terminology", "pitfall", "few_shot"]
    version: int
    created_at: str
    updated_at: str
    payload: dict[str, Any] = Field(default_factory=dict)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]


class EvolutionStore:
    """Versioned JSON-backed store with one-click rollback for agent self-evolution."""

    def __init__(
        self,
        store_path: str | Path | None = None,
        config: WarehouseConfig | None = None,
    ) -> None:
        resolved = (
            store_path
            or os.environ.get("WAREHOUSE_EVOLUTION_PATH")
            or "data/warehouse/evolution_store.json"
        )
        self.path = Path(resolved)
        self.config = config or WarehouseConfig()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists() or not self.path.read_text(encoding="utf-8").strip():
            return {"version": 0, "active_entries": {}, "history": []}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data.setdefault("version", 0)
        data.setdefault("active_entries", {})
        data.setdefault("history", [])
        return data

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def _upsert(
        self,
        entry_id: str,
        kind: Literal["terminology", "pitfall", "few_shot"],
        payload: dict[str, Any],
        reason: str,
    ) -> dict[str, Any]:
        data = self._load()
        new_version = int(data["version"]) + 1
        now = _now_iso()

        prev_entry = data["active_entries"].get(entry_id)
        created_at = prev_entry["created_at"] if prev_entry else now

        entry = EvolutionEntry(
            entry_id=entry_id,
            kind=kind,
            version=new_version,
            created_at=created_at,
            updated_at=now,
            payload=payload,
        ).model_dump()

        data["version"] = new_version
        data["active_entries"][entry_id] = entry
        data["history"].append(
            {
                "version": new_version,
                "timestamp": now,
                "action": "update" if prev_entry else "add",
                "entry_id": entry_id,
                "kind": kind,
                "previous_state": prev_entry,
                "new_state": entry,
                "reason": reason,
            }
        )
        self._save(data)
        return entry

    def remember_terminology(
        self,
        alias: str,
        canonical_target: str,
        *,
        target_type: Literal["metric", "column", "table", "filter"] = "metric",
        description: str = "",
        confirmed_by_user: bool = True,
    ) -> dict[str, Any]:
        """Persist a user-confirmed colloquial alias -> canonical warehouse term."""
        if not confirmed_by_user:
            raise EvolutionValidationError("Terminology memory requires explicit user confirmation.")
        clean_alias = alias.strip()
        clean_target = canonical_target.strip()
        if not clean_alias or not clean_target:
            raise EvolutionValidationError("Both alias and canonical_target must be non-empty.")

        entry_id = f"term:{clean_alias.lower()}"
        payload = {
            "alias": clean_alias,
            "canonical_target": clean_target,
            "target_type": target_type,
            "description": description,
            "confirmed_by_user": True,
        }
        return self._upsert(entry_id, "terminology", payload, reason="user_confirmed_terminology")

    def record_pitfall(
        self,
        table_name: str,
        pitfall_summary: str,
        *,
        error_pattern: str = "",
        fix_guidance: str = "",
        source_trace: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Record a table-level pitfall lesson distilled from self-healing query retries."""
        clean_table = table_name.strip()
        clean_summary = pitfall_summary.strip()
        if not clean_table or not clean_summary:
            raise EvolutionValidationError("table_name and pitfall_summary are required.")

        entry_id = f"pitfall:{clean_table.lower()}:{_short_hash(clean_summary)}"
        payload = {
            "table_name": clean_table,
            "pitfall_summary": clean_summary,
            "error_pattern": error_pattern,
            "fix_guidance": fix_guidance,
            "trace_steps": len(source_trace) if source_trace else 0,
        }
        return self._upsert(entry_id, "pitfall", payload, reason="self_healing_pitfall_distilled")

    def promote_few_shot(
        self,
        question: str,
        sql: str,
        *,
        score: float,
        min_score: float = 0.85,
        tags: list[str] | None = None,
        config: WarehouseConfig | None = None,
    ) -> dict[str, Any]:
        """Promote a high-scoring Q&A pair to few-shot memory after guardrails validation."""
        if score < min_score:
            raise EvolutionValidationError(
                f"Score {score} is below promotion threshold {min_score}."
            )

        guard = validate_and_rewrite_sql(sql, config or self.config)
        if not guard.allowed or not guard.rewritten_sql:
            raise EvolutionValidationError(
                f"SQL failed guardrails validation: {guard.error} ({guard.fix_hint or ''})"
            )

        clean_q = question.strip()
        entry_id = f"few_shot:{_short_hash(clean_q)}"
        payload = {
            "question": clean_q,
            "sql": guard.rewritten_sql,
            "original_sql": sql,
            "score": float(score),
            "tags": tags or [],
        }
        return self._upsert(entry_id, "few_shot", payload, reason="high_score_few_shot_promoted")

    def rollback_entry(self, entry_id: str, reason: str = "manual_rollback") -> dict[str, Any]:
        """One-click rollback of a single evolution entry to its previous state."""
        data = self._load()
        history: list[dict[str, Any]] = data["history"]

        last_event = next(
            (h for h in reversed(history) if h.get("entry_id") == entry_id),
            None,
        )
        if last_event is None:
            raise KeyError(f"No evolution history found for entry_id '{entry_id}'.")

        prev_state = last_event.get("previous_state")
        current_state = data["active_entries"].get(entry_id)
        new_version = int(data["version"]) + 1
        now = _now_iso()

        if prev_state is None:
            data["active_entries"].pop(entry_id, None)
        else:
            data["active_entries"][entry_id] = prev_state

        data["version"] = new_version
        data["history"].append(
            {
                "version": new_version,
                "timestamp": now,
                "action": "rollback",
                "entry_id": entry_id,
                "kind": last_event.get("kind"),
                "previous_state": current_state,
                "new_state": prev_state,
                "reason": reason,
            }
        )
        self._save(data)
        return {
            "status": "rolled_back",
            "entry_id": entry_id,
            "version": new_version,
            "restored_state": prev_state,
        }

    def list_entries(
        self,
        *,
        kind: str | None = None,
        table_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """List currently active evolution entries."""
        data = self._load()
        entries = list(data["active_entries"].values())
        if kind:
            entries = [e for e in entries if e.get("kind") == kind]
        if table_name:
            t_lower = table_name.lower()
            entries = [
                e
                for e in entries
                if t_lower in str(e.get("payload", {}).get("table_name", "")).lower()
            ]
        return entries

    def get_history(self, entry_id: str | None = None) -> list[dict[str, Any]]:
        """Return versioned evolution audit log."""
        history = self._load().get("history", [])
        if entry_id:
            return [h for h in history if h.get("entry_id") == entry_id]
        return history

    def get_current_version(self) -> int:
        return int(self._load().get("version", 0))

    def get_prompt_context(
        self,
        query: str = "",
        tables: list[str] | None = None,
        limit: int = 10,
    ) -> dict[str, list[dict[str, Any]]]:
        """Return active terminology, relevant pitfalls, and few-shot examples for prompt injection."""
        terms = self.list_entries(kind="terminology")
        pitfalls = self.list_entries(kind="pitfall")
        if tables:
            t_set = {t.lower() for t in tables}
            pitfalls = [
                p
                for p in pitfalls
                if any(t in str(p["payload"].get("table_name", "")).lower() for t in t_set)
            ]
        examples = self.list_entries(kind="few_shot")
        if query:
            q_lower = query.lower()
            examples.sort(
                key=lambda e: sum(
                    1 for w in q_lower.split() if w in str(e["payload"].get("question", "")).lower()
                ),
                reverse=True,
            )

        return {
            "terminology": terms[:limit],
            "pitfalls": pitfalls[:limit],
            "few_shots": examples[:limit],
        }

    def get_metric_starter_questions(
        self,
        metric_name: str,
        *,
        base_table: str = "",
        display_name: str = "",
        synonyms: list[str] | None = None,
        static_questions: list[str] | None = None,
        limit: int = 4,
    ) -> list[dict[str, Any]]:
        """Blend high-scoring evolved few-shot Q&As with static starter questions for a metric."""
        evolved_items: list[dict[str, Any]] = []
        keywords = {
            k.strip().lower()
            for k in [metric_name, display_name, *(synonyms or [])]
            if k and k.strip()
        }
        table_bare = base_table.split(".")[-1].lower() if base_table else ""

        few_shots = self.list_entries(kind="few_shot")
        # Sort by highest score then most recent version
        few_shots.sort(
            key=lambda e: (float(e.get("payload", {}).get("score", 0.0)), int(e.get("version", 0))),
            reverse=True,
        )

        seen_q: set[str] = set()
        for entry in few_shots:
            payload = entry.get("payload") or {}
            q_text = str(payload.get("question") or "").strip()
            sql_text = str(payload.get("sql") or "").lower()
            tags = {str(t).strip().lower() for t in (payload.get("tags") or [])}
            if not q_text or q_text in seen_q:
                continue

            q_low = q_text.lower()
            matched = (
                metric_name.lower() in tags
                or any(kw in q_low for kw in keywords)
                or (table_bare and table_bare in sql_text and any(kw in sql_text for kw in keywords))
            )
            if matched:
                seen_q.add(q_text)
                evolved_items.append(
                    {
                        "question": q_text,
                        "source": "evolution",
                        "score": float(payload.get("score", 0.0)),
                        "entry_id": entry.get("entry_id"),
                    }
                )
            if len(evolved_items) >= limit:
                break

        result = list(evolved_items)
        for sq in static_questions or []:
            sq_clean = str(sq).strip()
            if sq_clean and sq_clean not in seen_q:
                seen_q.add(sq_clean)
                result.append(
                    {
                        "question": sq_clean,
                        "source": "certified_default",
                        "score": None,
                        "entry_id": None,
                    }
                )
            if len(result) >= limit:
                break

        return result[:limit]
