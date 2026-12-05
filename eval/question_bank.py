"""Dynamic evaluation question bank with live DuckDB verification, snapshot freezing, and conversation export."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import duckdb
from pydantic import BaseModel, Field

from mcp_server.config import WarehouseConfig
from mcp_server.guardrails import validate_and_rewrite_sql


class QuestionVerificationError(ValueError):
    """Raised when a custom evaluation question fails SQL guardrail or DuckDB execution verification."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _serialize_cell(val: Any) -> Any:
    if val is None or isinstance(val, (str, int, float, bool)):
        return val
    return str(val)


def _make_question_id(question: str, prefix: str = "q") -> str:
    digest = hashlib.sha256(question.encode("utf-8")).hexdigest()[:10]
    return f"{prefix}_{digest}"


class QuestionItem(BaseModel):
    """Schema for an evaluation question with frozen baseline snapshot."""

    id: str
    question: str
    business_stage: str
    question_type: str
    expected_sql: str = ""
    expected_tables: list[str] = Field(default_factory=list)
    snapshot: dict[str, Any] | None = None
    status: Literal["active", "regression_guard", "pending_fix"] = "active"
    bad_sql: str | None = None
    error_notes: str | None = None
    created_at: str = Field(default_factory=_now_iso)
    updated_at: str = Field(default_factory=_now_iso)


class QuestionBank:
    """JSON-backed CRUD question bank with live DuckDB snapshot freezing."""

    def __init__(
        self,
        bank_path: str | Path = "eval/custom_questions.json",
        duckdb_path: str | Path = "data/warehouse/olist_dw.duckdb",
        config: WarehouseConfig | None = None,
    ) -> None:
        self.bank_path = Path(bank_path)
        self.duckdb_path = Path(duckdb_path)
        self.config = config or WarehouseConfig(duckdb_path=str(self.duckdb_path))

    def _load(self) -> list[dict[str, Any]]:
        if not self.bank_path.exists() or not self.bank_path.read_text(encoding="utf-8").strip():
            return []
        data = json.loads(self.bank_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return list(data.get("questions", []))
        return list(data)

    def _save(self, items: list[dict[str, Any]]) -> None:
        self.bank_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": _now_iso(),
            "count": len(items),
            "questions": items,
        }
        self.bank_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def _verify_and_freeze_snapshot(
        self,
        sql: str,
        *,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        """Validate SQL with guardrails, execute on DuckDB, and freeze baseline result snapshot."""
        guard = validate_and_rewrite_sql(sql, self.config)
        if not guard.allowed or not guard.rewritten_sql:
            raise QuestionVerificationError(
                f"SQL blocked by guardrails: {guard.error} ({guard.fix_hint or ''})"
            )

        if not self.duckdb_path.exists():
            raise QuestionVerificationError(f"DuckDB file not found: {self.duckdb_path}")

        con = duckdb.connect(str(self.duckdb_path), read_only=True)
        try:
            cursor = con.execute(guard.rewritten_sql)
            columns = [desc[0] for desc in (cursor.description or [])]
            raw_rows = cursor.fetchall()
        except duckdb.Error as exc:
            raise QuestionVerificationError(f"DuckDB execution failed: {exc}") from exc
        finally:
            con.close()

        if not allow_empty and len(raw_rows) == 0:
            raise QuestionVerificationError("Verification query returned 0 rows (empty result).")

        rows = [
            {col: _serialize_cell(val) for col, val in zip(columns, row)}
            for row in raw_rows
        ]
        return {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "verified_sql": guard.rewritten_sql,
            "frozen_at": _now_iso(),
        }

    def add_question(
        self,
        question: str,
        business_stage: str,
        question_type: str,
        expected_sql: str,
        *,
        expected_tables: list[str] | None = None,
        question_id: str | None = None,
        status: Literal["active", "regression_guard", "pending_fix"] = "active",
        verify_on_duckdb: bool = True,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        """Add a new test question, running live DuckDB verification and freezing its snapshot."""
        items = self._load()
        qid = question_id or _make_question_id(question)
        if any(it.get("id") == qid for it in items):
            raise ValueError(f"Question with id '{qid}' already exists.")

        snapshot = None
        if verify_on_duckdb:
            snapshot = self._verify_and_freeze_snapshot(expected_sql, allow_empty=allow_empty)

        now = _now_iso()
        item = QuestionItem(
            id=qid,
            question=question.strip(),
            business_stage=business_stage.strip(),
            question_type=question_type.strip(),
            expected_sql=expected_sql.strip(),
            expected_tables=expected_tables or [],
            snapshot=snapshot,
            status=status,
            created_at=now,
            updated_at=now,
        ).model_dump()

        items.append(item)
        self._save(items)
        return item

    def get_question(self, question_id: str) -> dict[str, Any] | None:
        return next((it for it in self._load() if it.get("id") == question_id), None)

    def list_questions(
        self,
        *,
        business_stage: str | None = None,
        question_type: str | None = None,
        status: str | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        items = self._load()
        if business_stage:
            items = [it for it in items if it.get("business_stage") == business_stage]
        if question_type:
            items = [it for it in items if it.get("question_type") == question_type]
        if status:
            items = [it for it in items if it.get("status") == status]
        if search:
            s_lower = search.lower()
            items = [
                it
                for it in items
                if s_lower in str(it.get("question", "")).lower()
                or s_lower in str(it.get("expected_sql", "")).lower()
            ]
        return items

    def update_question(
        self,
        question_id: str,
        *,
        question: str | None = None,
        business_stage: str | None = None,
        question_type: str | None = None,
        expected_sql: str | None = None,
        expected_tables: list[str] | None = None,
        status: Literal["active", "regression_guard", "pending_fix"] | None = None,
        error_notes: str | None = None,
        reverify: bool = True,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        items = self._load()
        idx = next((i for i, it in enumerate(items) if it.get("id") == question_id), None)
        if idx is None:
            raise KeyError(f"Question '{question_id}' not found.")

        item = dict(items[idx])
        if question is not None:
            item["question"] = question.strip()
        if business_stage is not None:
            item["business_stage"] = business_stage.strip()
        if question_type is not None:
            item["question_type"] = question_type.strip()
        if expected_tables is not None:
            item["expected_tables"] = expected_tables
        if status is not None:
            item["status"] = status
        if error_notes is not None:
            item["error_notes"] = error_notes
        if expected_sql is not None:
            item["expected_sql"] = expected_sql.strip()
            if reverify and item["expected_sql"]:
                item["snapshot"] = self._verify_and_freeze_snapshot(
                    item["expected_sql"], allow_empty=allow_empty
                )

        item["updated_at"] = _now_iso()
        items[idx] = item
        self._save(items)
        return item

    def delete_question(self, question_id: str) -> bool:
        items = self._load()
        new_items = [it for it in items if it.get("id") != question_id]
        if len(new_items) == len(items):
            return False
        self._save(new_items)
        return True

    def save_from_conversation(
        self,
        question: str,
        *,
        is_correct: bool,
        generated_sql: str,
        corrected_sql: str | None = None,
        business_stage: str = "通用",
        question_type: str = "回归保护",
        expected_tables: list[str] | None = None,
        error_notes: str | None = None,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        """One-click export from chat: save correct answer as regression_guard or wrong answer as pending_fix."""
        items = self._load()
        now = _now_iso()

        if is_correct:
            qid = _make_question_id(question, prefix="reg")
            snapshot = self._verify_and_freeze_snapshot(generated_sql, allow_empty=allow_empty)
            item = QuestionItem(
                id=qid,
                question=question.strip(),
                business_stage=business_stage.strip(),
                question_type=question_type.strip(),
                expected_sql=generated_sql.strip(),
                expected_tables=expected_tables or [],
                snapshot=snapshot,
                status="regression_guard",
                created_at=now,
                updated_at=now,
            ).model_dump()
        else:
            qid = _make_question_id(question, prefix="fix")
            snapshot = None
            resolved_sql = (corrected_sql or "").strip()
            if resolved_sql:
                snapshot = self._verify_and_freeze_snapshot(resolved_sql, allow_empty=allow_empty)
            item = QuestionItem(
                id=qid,
                question=question.strip(),
                business_stage=business_stage.strip(),
                question_type=question_type.strip(),
                expected_sql=resolved_sql,
                expected_tables=expected_tables or [],
                snapshot=snapshot,
                status="pending_fix",
                bad_sql=generated_sql.strip(),
                error_notes=error_notes,
                created_at=now,
                updated_at=now,
            ).model_dump()

        existing_idx = next((i for i, it in enumerate(items) if it.get("id") == qid), None)
        if existing_idx is not None:
            item["created_at"] = items[existing_idx].get("created_at", now)
            items[existing_idx] = item
        else:
            items.append(item)

        self._save(items)
        return item
