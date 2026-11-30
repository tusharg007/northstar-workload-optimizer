"""Governed analyst agent: warehouse schema, scoped views and agent state.

Revision ID: 20261201_0008
Revises: b83f04a51468
"""

from typing import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261201_0008"
down_revision: str | None = "b83f04a51468"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_SCOPE = "current_setting('northstar.scope', true)"


def _timestamp(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=nullable,
        server_default=None if nullable else sa.func.now(),
    )


def upgrade() -> None:
    op.create_table(
        "analyst_runs",
        sa.Column("run_id", sa.String(36), primary_key=True),
        sa.Column("scope", sa.String(64), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("answer", sa.Text()),
        sa.Column("sql_text", sa.Text()),
        sa.Column("row_count", sa.Integer()),
        sa.Column("steps_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("latency_ms", sa.Integer()),
        sa.Column("memory_ids", JSON_TYPE, nullable=False),
        sa.Column("run_hash", sa.String(64), nullable=False),
        _timestamp("created_at"),
        sa.CheckConstraint(
            "status IN ('COMPLETED', 'ABSTAINED', 'FAILED')",
            name="ck_analyst_runs_status",
        ),
    )
    op.create_index("ix_analyst_runs_created_at", "analyst_runs", ["created_at"])
    op.create_table(
        "analyst_steps",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "run_id",
            sa.String(36),
            sa.ForeignKey("analyst_runs.run_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("step_index", sa.Integer(), nullable=False),
        sa.Column("tool", sa.String(64), nullable=False),
        sa.Column("arguments", JSON_TYPE, nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("detail", sa.String(500)),
        sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
        _timestamp("created_at"),
        sa.UniqueConstraint("run_id", "step_index", name="uq_analyst_steps_run_step"),
    )
    op.create_index("ix_analyst_steps_run_id", "analyst_steps", ["run_id"])
    op.create_table(
        "analyst_memory",
        sa.Column("memory_id", sa.String(36), primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("question", sa.Text()),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("sql_text", sa.Text()),
        sa.Column("source_run_id", sa.String(36)),
        sa.Column("use_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_by", sa.String(128), nullable=False),
        _timestamp("created_at"),
        sa.CheckConstraint(
            "kind IN ('definition', 'correction', 'verified_query')",
            name="ck_analyst_memory_kind",
        ),
    )
    op.create_table(
        "analyst_jobs",
        sa.Column("job_id", sa.String(36), primary_key=True),
        sa.Column("scope", sa.String(64), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("run_id", sa.String(36)),
        sa.Column("error", sa.String(500)),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lease_owner", sa.String(128)),
        _timestamp("lease_expires_at", nullable=True),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        _timestamp("completed_at", nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED')",
            name="ck_analyst_jobs_status",
        ),
    )
    op.create_index("ix_analyst_jobs_due", "analyst_jobs", ["status", "lease_expires_at"])

    if op.get_bind().dialect.name != "postgresql":
        return

    # Warehouse-style base tables. Only the scoped views below are ever granted
    # to the analyst principal; the base tables stay private to the app owner.
    op.execute("CREATE SCHEMA analytics")
    op.execute(
        """
        CREATE TABLE analytics.fact_expenses (
            expense_id text PRIMARY KEY,
            employee_id text NOT NULL,
            department text NOT NULL,
            transaction_date date,
            submission_date date,
            approval_date date,
            submission_lag_days integer,
            approval_lag_days integer,
            merchant text,
            category text,
            amount numeric(14, 2) NOT NULL,
            currency text NOT NULL,
            payment_method text,
            receipt_attached boolean,
            status text,
            policy_compliant boolean,
            confidence_score numeric(5, 3),
            anomaly_type text
        )
        """
    )
    op.execute(
        """
        CREATE TABLE analytics.dim_employees (
            employee_id text PRIMARY KEY,
            department text NOT NULL,
            hire_date date
        )
        """
    )
    # Scope rule: no scope set means no rows. 'all' means finance-wide access.
    # security_barrier stops user-supplied predicates from running before the
    # scope filter.
    op.execute(
        f"""
        CREATE VIEW analytics.expenses_v WITH (security_barrier = true) AS
        SELECT expense_id, employee_id, department, transaction_date,
               submission_date, approval_date, submission_lag_days,
               approval_lag_days, merchant, category, amount, currency,
               payment_method, receipt_attached, status, policy_compliant,
               confidence_score, anomaly_type
        FROM analytics.fact_expenses
        WHERE {_SCOPE} = 'all' OR department = {_SCOPE}
        """
    )
    op.execute(
        f"""
        CREATE VIEW analytics.employees_v WITH (security_barrier = true) AS
        SELECT employee_id, department, hire_date
        FROM analytics.dim_employees
        WHERE {_SCOPE} = 'all' OR department = {_SCOPE}
        """
    )
    op.execute(
        f"""
        CREATE VIEW analytics.live_expenses_v WITH (security_barrier = true) AS
        SELECT expense_id, department, category, amount, currency, status,
               risk_level, approver_role, created_at, decided_at
        FROM public.expenses
        WHERE {_SCOPE} = 'all' OR department = {_SCOPE}
        """
    )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP SCHEMA IF EXISTS analytics CASCADE")
    op.drop_index("ix_analyst_jobs_due", table_name="analyst_jobs")
    op.drop_table("analyst_jobs")
    op.drop_table("analyst_memory")
    op.drop_index("ix_analyst_steps_run_id", table_name="analyst_steps")
    op.drop_table("analyst_steps")
    op.drop_index("ix_analyst_runs_created_at", table_name="analyst_runs")
    op.drop_table("analyst_runs")
