"""Read-only warehouse executor running as the least-privilege analyst role."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import psycopg

from app.analyst.catalog import DEPARTMENTS
from app.analyst.sql_guard import MAX_ROWS, GuardedSQL

DEFAULT_TIMEOUT_MS = 5000


class WarehouseNotConfigured(RuntimeError):
    """No analyst database principal is configured for this process."""


class WarehouseError(RuntimeError):
    """The query failed in the database; the message is safe to show the agent."""


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool = False
    duration_ms: int = 0
    extra: dict = field(default_factory=dict)

    @property
    def row_count(self) -> int:
        return len(self.rows)


def analyst_dsn() -> str:
    value = os.getenv("NORTHSTAR_ANALYST_DATABASE_URL", "").strip()
    if not value:
        raise WarehouseNotConfigured(
            "The analyst warehouse is not configured. Set NORTHSTAR_ANALYST_DATABASE_URL "
            "to the northstar_analyst_ro connection string."
        )
    return value.replace("postgresql+psycopg://", "postgresql://", 1)


def valid_scope(scope: str) -> str:
    """Scopes are chosen by the server from the caller identity, never by the model."""
    if scope == "all" or scope in DEPARTMENTS:
        return scope
    raise ValueError(f"Unknown scope {scope!r}. Use 'all' or one of: {', '.join(DEPARTMENTS)}")


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "<binary>"
    return value


def run_query(
    guarded: GuardedSQL,
    scope: str,
    *,
    dsn: str | None = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
) -> QueryResult:
    scope = valid_scope(scope)
    started = time.perf_counter()
    try:
        with psycopg.connect(dsn or analyst_dsn(), connect_timeout=5) as connection:
            connection.read_only = True
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('northstar.scope', %s, true)", (scope,))
                cursor.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
                cursor.execute(guarded.executable)
                columns = [column.name for column in cursor.description or []]
                fetched = cursor.fetchmany(MAX_ROWS + 1)
    except psycopg.errors.QueryCanceled as exc:
        raise WarehouseError(f"The query took longer than {timeout_ms // 1000} s and was cancelled.") from exc
    except psycopg.errors.InsufficientPrivilege as exc:
        raise WarehouseError("Permission denied: only the analytics views are available.") from exc
    except psycopg.Error as exc:
        first_line = (str(exc).strip().splitlines() or ["Query failed."])[0]
        raise WarehouseError(first_line[:300]) from exc
    truncated = len(fetched) > MAX_ROWS
    rows = [[_jsonable(cell) for cell in row] for row in fetched[:MAX_ROWS]]
    return QueryResult(
        columns=columns,
        rows=rows,
        truncated=truncated,
        duration_ms=int((time.perf_counter() - started) * 1000),
    )
