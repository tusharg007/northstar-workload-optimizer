"""Semantic layer: the only views the analyst may query, with business meaning."""

from __future__ import annotations

from dataclasses import dataclass

DEPARTMENTS = ("Finance", "HR", "IT", "Marketing", "Operations", "Sales")


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    description: str


@dataclass(frozen=True)
class View:
    name: str
    description: str
    columns: tuple[Column, ...]

    @property
    def qualified(self) -> str:
        return f"analytics.{self.name}"


VIEWS: tuple[View, ...] = (
    View(
        "expenses_v",
        "One row per submitted expense (historical warehouse data, 2026).",
        (
            Column("expense_id", "text", "Unique expense id, e.g. EXP-00001"),
            Column("employee_id", "text", "Submitting employee, joins employees_v"),
            Column("department", "text", "Employee department"),
            Column("transaction_date", "date", "Date the money was spent"),
            Column("submission_date", "date", "Date the claim was submitted"),
            Column("approval_date", "date", "Date the claim was decided; null if not decided"),
            Column("submission_lag_days", "integer", "Days from spend to submission"),
            Column("approval_lag_days", "integer", "Days from submission to approval"),
            Column("merchant", "text", "Merchant name"),
            Column("category", "text", "Expense category, e.g. Travel, Meals"),
            Column("amount", "numeric", "Amount in the ORIGINAL currency (see currency); never sum across currencies"),
            Column("currency", "text", "ISO currency code of amount"),
            Column("payment_method", "text", "How it was paid, e.g. Corporate Card"),
            Column("receipt_attached", "boolean", "Whether a receipt was attached"),
            Column("status", "text", "Workflow status, e.g. Approved, Rejected, Under Review"),
            Column("policy_compliant", "boolean", "Passed the automated policy check"),
            Column("confidence_score", "numeric", "Model confidence 0-1 for the automated check"),
            Column("anomaly_type", "text", "Detected anomaly label, 'none' when clean"),
        ),
    ),
    View(
        "employees_v",
        "One row per employee, de-identified (no names or emails).",
        (
            Column("employee_id", "text", "Employee id"),
            Column("department", "text", "Department"),
            Column("hire_date", "date", "Hire date"),
        ),
    ),
    View(
        "live_expenses_v",
        "Expenses processed live by the North Star pipeline (small, current).",
        (
            Column("expense_id", "text", "Expense id"),
            Column("department", "text", "Department"),
            Column("category", "text", "Category"),
            Column("amount", "numeric", "Amount in the original currency"),
            Column("currency", "text", "ISO currency code"),
            Column("status", "text", "Pipeline status"),
            Column("risk_level", "text", "Risk level assigned by the policy engine"),
            Column("approver_role", "text", "Role that must approve"),
            Column("created_at", "timestamptz", "When the expense was received"),
            Column("decided_at", "timestamptz", "When it was decided; null if pending"),
        ),
    ),
)

ALLOWED_RELATIONS = frozenset(view.qualified for view in VIEWS)

GLOSSARY = (
    "Amounts are in the original currency; group by currency or filter to one currency before summing.",
    "An 'approved expense' means status = 'Approved'.",
    "The warehouse is read-only and scoped to the caller's department.",
)


def view_by_name(name: str) -> View | None:
    wanted = name.strip().lower().removeprefix("analytics.")
    return next((view for view in VIEWS if view.name == wanted), None)


def describe_view(view: View) -> dict:
    return {
        "view": view.qualified,
        "description": view.description,
        "columns": [
            {"name": c.name, "type": c.type, "description": c.description}
            for c in view.columns
        ],
    }


def catalog_summary() -> str:
    """Compact schema text for the agent prompt (kept short to save tokens)."""
    lines = []
    for view in VIEWS:
        columns = ", ".join(f"{c.name} {c.type}" for c in view.columns)
        lines.append(f"{view.qualified}({columns}): {view.description}")
    lines.extend(GLOSSARY)
    return "\n".join(lines)
