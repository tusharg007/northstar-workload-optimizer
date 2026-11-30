"""Load the demo expense dataset into the analytics warehouse tables.

Names, emails and approver names are intentionally not loaded: the analyst
works on de-identified facts.
"""

from __future__ import annotations

import argparse
import csv
import os
from pathlib import Path

import psycopg

PROJECT_DIR = Path(__file__).resolve().parents[1]
FACT_COLUMNS = (
    "expense_id", "employee_id", "department", "transaction_date",
    "submission_date", "approval_date", "submission_lag_days",
    "approval_lag_days", "merchant", "category", "amount", "currency",
    "payment_method", "receipt_attached", "status", "policy_compliant",
    "confidence_score", "anomaly_type",
)
BOOLEAN_COLUMNS = {"receipt_attached", "policy_compliant"}


def _value(column: str, raw: str):
    raw = raw.strip()
    if raw == "":
        return None
    if column in BOOLEAN_COLUMNS:
        return raw.lower() == "true"
    return raw


def load_facts(data_dir: Path) -> list[tuple]:
    with (data_dir / "expenses.csv").open(encoding="utf-8", newline="") as handle:
        return [
            tuple(_value(column, row[column]) for column in FACT_COLUMNS)
            for row in csv.DictReader(handle)
        ]


def load_employees(data_dir: Path) -> list[tuple]:
    with (data_dir / "employees.csv").open(encoding="utf-8", newline="") as handle:
        return [
            (row["employee_id"], row["department"], _value("hire_date", row["hire_date"]))
            for row in csv.DictReader(handle)
        ]


def seed(dsn: str, data_dir: Path) -> tuple[int, int]:
    dsn = dsn.replace("postgresql+psycopg://", "postgresql://", 1)
    facts, employees = load_facts(data_dir), load_employees(data_dir)
    placeholders = ", ".join(["%s"] * len(FACT_COLUMNS))
    with psycopg.connect(dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute("TRUNCATE analytics.fact_expenses, analytics.dim_employees")
            cursor.executemany(
                f"INSERT INTO analytics.fact_expenses ({', '.join(FACT_COLUMNS)}) "
                f"VALUES ({placeholders})",
                facts,
            )
            cursor.executemany(
                "INSERT INTO analytics.dim_employees (employee_id, department, hire_date) "
                "VALUES (%s, %s, %s)",
                employees,
            )
    return len(facts), len(employees)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default=os.getenv("NORTHSTAR_DATABASE_URL"))
    parser.add_argument("--data-dir", type=Path, default=PROJECT_DIR / "data")
    args = parser.parse_args()
    if not args.dsn:
        parser.error("--dsn or NORTHSTAR_DATABASE_URL is required")
    facts, employees = seed(args.dsn, args.data_dir)
    print(f"PASS: loaded {facts} expense facts and {employees} employees")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
