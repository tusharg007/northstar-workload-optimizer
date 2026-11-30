"""Durable analyst memory: definitions, corrections and verified queries."""

from __future__ import annotations

import math
import re
from uuid import uuid4

from sqlalchemy import select

from app.db.models import AnalystMemory
from app.db.session import Database

_STOP = frozenset(
    "the a an of in on for to and or is are was were be by with from at as it "
    "this that what which who how many much show me give list tell total per "
    "all any each".split()
)
KINDS = ("definition", "correction", "verified_query")


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9_]+", (text or "").lower())
    return {w[:-1] if w.endswith("s") and len(w) > 3 else w for w in words if len(w) > 2 and w not in _STOP}


def _view(row: AnalystMemory) -> dict:
    return {
        "memory_id": row.memory_id,
        "kind": row.kind,
        "question": row.question,
        "text": row.text_value,
        "sql": row.sql_text,
        "source_run_id": row.source_run_id,
        "use_count": row.use_count,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


class AnalystMemoryStore:
    def __init__(self, database: Database) -> None:
        self.database = database

    def add(
        self,
        kind: str,
        text: str,
        *,
        question: str | None = None,
        sql: str | None = None,
        source_run_id: str | None = None,
        created_by: str = "analyst",
    ) -> dict:
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        if not text.strip():
            raise ValueError("memory text is required")
        with self.database.transaction() as session:
            duplicate = session.scalars(
                select(AnalystMemory).where(
                    AnalystMemory.kind == kind,
                    AnalystMemory.text_value == text.strip(),
                    AnalystMemory.sql_text == sql,
                )
            ).first()
            if duplicate is not None:
                return _view(duplicate)
            row = AnalystMemory(
                memory_id=str(uuid4()),
                kind=kind,
                question=question,
                text_value=text.strip(),
                sql_text=sql,
                source_run_id=source_run_id,
                created_by=created_by,
            )
            session.add(row)
            session.flush()
            return _view(row)

    def list(self, limit: int = 100) -> list[dict]:
        with self.database.session() as session:
            rows = session.scalars(
                select(AnalystMemory).order_by(AnalystMemory.created_at.desc()).limit(limit)
            ).all()
            return [_view(row) for row in rows]

    def recall(self, question: str, limit: int = 3) -> list[dict]:
        """Top memories by keyword overlap with the question (no embeddings needed)."""
        wanted = _tokens(question)
        if not wanted:
            return []
        scored: list[tuple[float, AnalystMemory]] = []
        with self.database.session() as session:
            for row in session.scalars(select(AnalystMemory)).all():
                haystack = _tokens(f"{row.question or ''} {row.text_value}")
                overlap = len(wanted & haystack)
                if overlap == 0:
                    continue
                score = overlap / math.sqrt(len(haystack) or 1)
                if row.kind != "verified_query":
                    score *= 1.2  # explicit human guidance outranks a replayed query
                scored.append((score, row))
            scored.sort(key=lambda item: (-item[0], item[1].created_at or 0))
            chosen = [row for _, row in scored[:limit]]
            result = [_view(row) for row in chosen]
        if result:
            with self.database.transaction() as session:
                for item in result:
                    row = session.get(AnalystMemory, item["memory_id"])
                    row.use_count += 1
        return result
