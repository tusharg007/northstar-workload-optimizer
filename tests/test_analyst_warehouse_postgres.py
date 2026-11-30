"""Live PostgreSQL checks of the analyst role boundary (skipped without a database)."""

from __future__ import annotations

import os

import psycopg
import pytest

from app.analyst.catalog import DEPARTMENTS, VIEWS
from app.analyst.sql_guard import validate_sql
from app.analyst.warehouse import WarehouseError, run_query, valid_scope

DSN = os.getenv("NORTHSTAR_ANALYST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not DSN, reason="NORTHSTAR_ANALYST_DATABASE_URL is not configured"
)


def _run(sql: str, scope: str):
    return run_query(validate_sql(sql), scope)


def test_department_scope_only_sees_its_own_rows():
    result = _run("SELECT department, count(*) FROM analytics.expenses_v GROUP BY department", "Marketing")
    assert [row[0] for row in result.rows] == ["Marketing"]


def test_all_scope_sees_every_department():
    result = _run("SELECT count(DISTINCT department) FROM analytics.expenses_v", "all")
    assert result.rows[0][0] == len(DEPARTMENTS)


def test_missing_or_unknown_scope_is_refused():
    with pytest.raises(ValueError):
        valid_scope("everyone")
    with pytest.raises(ValueError):
        valid_scope("")


def test_row_cap_marks_results_as_truncated():
    result = _run("SELECT expense_id FROM analytics.expenses_v", "all")
    assert result.row_count == 500 and result.truncated


def test_slow_queries_are_cancelled():
    sql = (
        "SELECT count(*) FROM analytics.expenses_v a, analytics.expenses_v b, "
        "analytics.expenses_v c WHERE a.amount < b.amount AND b.amount < c.amount"
    )
    with pytest.raises(WarehouseError, match="longer than"):
        run_query(validate_sql(sql), "all", timeout_ms=300)


def test_role_cannot_read_base_tables_or_write_even_without_the_guard():
    dsn = DSN.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(dsn) as connection:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SELECT count(*) FROM analytics.fact_expenses")
    with psycopg.connect(dsn) as connection:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SELECT count(*) FROM public.expenses")
    with psycopg.connect(dsn) as connection:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            connection.execute("DROP VIEW analytics.expenses_v")


def test_catalog_matches_the_deployed_views():
    dsn = DSN.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(dsn) as connection:
        for view in VIEWS:
            cursor = connection.execute(f"SELECT * FROM {view.qualified} LIMIT 0")
            assert [c.name for c in cursor.description] == [c.name for c in view.columns]
