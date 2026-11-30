"""The SQL guard accepts analyst queries and rejects everything else."""

from __future__ import annotations

import pytest

from app.analyst.sql_guard import MAX_ROWS, SQLRejected, validate_sql

GOOD = [
    "SELECT department, count(*) FROM analytics.expenses_v GROUP BY department",
    "select sum(amount) as total from analytics.expenses_v where currency = 'USD' and status = 'Approved'",
    "SELECT date_trunc('month', transaction_date) AS m, round(avg(amount), 2) FROM analytics.expenses_v GROUP BY 1 ORDER BY 1;",
    "SELECT extract(month from transaction_date) AS m, count(*) FROM analytics.expenses_v GROUP BY 1",
    "WITH t AS (SELECT department, amount FROM analytics.expenses_v) SELECT department, max(amount) FROM t GROUP BY department",
    "SELECT e.department, count(*) FROM analytics.expenses_v e JOIN analytics.employees_v m ON e.employee_id = m.employee_id GROUP BY e.department",
    "SELECT category, amount::numeric(10,2) FROM analytics.expenses_v WHERE merchant = 'Update Inc' LIMIT 5",
    "SELECT department FROM analytics.expenses_v WHERE approval_date IS DISTINCT FROM submission_date",
    "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY amount) FROM analytics.expenses_v",
]


@pytest.mark.parametrize("sql", GOOD)
def test_valid_queries_are_wrapped_with_a_row_limit(sql):
    guarded = validate_sql(sql)
    assert guarded.executable.startswith("SELECT * FROM (")
    assert guarded.executable.endswith(f"LIMIT {MAX_ROWS + 1}")


def test_string_literals_are_preserved_in_the_executed_statement():
    guarded = validate_sql("SELECT count(*) FROM analytics.expenses_v WHERE merchant = 'Update Inc'")
    assert "'Update Inc'" in guarded.executable


BAD = {
    "write": "UPDATE analytics.fact_expenses SET amount = 0",
    "insert": "INSERT INTO analytics.fact_expenses (expense_id) VALUES ('x')",
    "ddl": "DROP VIEW analytics.expenses_v",
    "two statements": "SELECT 1 FROM analytics.expenses_v; DELETE FROM analytics.expenses_v",
    "select into": "SELECT * INTO leaked FROM analytics.expenses_v",
    "base table": "SELECT * FROM analytics.fact_expenses",
    "public table": "SELECT * FROM public.expenses",
    "unqualified table": "SELECT * FROM expenses",
    "observability": "SELECT * FROM observability.daily_expense_summary",
    "catalog": "SELECT * FROM pg_catalog.pg_roles",
    "information schema": "SELECT table_name FROM information_schema.tables",
    "scope escalation": "SELECT set_config('northstar.scope', 'all', true)",
    "scope read": "SELECT current_setting('northstar.scope') FROM analytics.expenses_v",
    "sleep": "SELECT pg_sleep(10) FROM analytics.expenses_v",
    "file read": "SELECT pg_read_file('/etc/passwd')",
    "unknown function": "SELECT dblink('x', 'select 1') FROM analytics.expenses_v",
    "comment bypass": "SELECT 1 FROM analytics.expenses_v -- ; DROP TABLE x",
    "block comment": "SELECT /* hi */ 1 FROM analytics.expenses_v",
    "quoted identifier": 'SELECT "amount" FROM analytics.expenses_v',
    "dollar quote": "SELECT $$x$$ FROM analytics.expenses_v",
    "for update": "SELECT * FROM analytics.expenses_v FOR UPDATE",
    "set": "SET northstar.scope = 'all'",
    "show": "SHOW ALL",
    "explain": "EXPLAIN SELECT * FROM analytics.expenses_v",
    "copy": "COPY analytics.expenses_v TO '/tmp/x'",
    "empty": "   ",
    "not select": "VACUUM",
    "comma join to hidden": "SELECT * FROM analytics.expenses_v e JOIN public.approval_tasks t ON true",
}


@pytest.mark.parametrize("name", sorted(BAD))
def test_unsafe_sql_is_rejected(name):
    with pytest.raises(SQLRejected):
        validate_sql(BAD[name])


def test_overlong_sql_is_rejected():
    with pytest.raises(SQLRejected):
        validate_sql("SELECT " + "1," * 3000 + "1 FROM analytics.expenses_v")


def test_keywords_inside_string_literals_do_not_trigger_rejection():
    guarded = validate_sql(
        "SELECT count(*) FROM analytics.expenses_v WHERE description = 'please delete; drop table'"
    )
    assert "please delete; drop table" in guarded.executable
