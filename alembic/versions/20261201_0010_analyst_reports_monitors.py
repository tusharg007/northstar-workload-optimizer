"""Saved spreadsheet reports, deterministic monitors and their alerts.

Revision ID: 20261201_0010
Revises: 20261201_0009
"""

from typing import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "20261201_0010"
down_revision: str | None = "20261201_0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _ts(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), nullable=nullable,
        server_default=None if nullable else sa.func.now(),
    )


def upgrade() -> None:
    op.create_table(
        "analyst_reports",
        sa.Column("report_id", sa.String(36), primary_key=True),
        sa.Column("sheet_name", sa.String(64), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("sql_text", sa.Text(), nullable=False),
        sa.Column("scope", sa.String(64), nullable=False),
        sa.Column("source_run_id", sa.String(36)),
        sa.Column("keep_updated", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_row_count", sa.Integer()),
        _ts("last_exported_at", nullable=True),
        _ts("created_at"),
        sa.UniqueConstraint("sheet_name", name="uq_analyst_reports_sheet_name"),
    )
    monitors = op.create_table(
        "analyst_monitors",
        sa.Column("monitor_id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("sql_text", sa.Text(), nullable=False),
        sa.Column("scope", sa.String(64), nullable=False),
        sa.Column("comparison", sa.String(2), nullable=False),
        sa.Column("threshold", sa.Float(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_value", sa.Float()),
        sa.Column("last_status", sa.String(16)),
        _ts("last_checked_at", nullable=True),
        _ts("created_at"),
        sa.CheckConstraint("comparison IN ('>', '>=', '<', '<=')", name="ck_analyst_monitors_comparison"),
    )
    op.create_table(
        "analyst_alerts",
        sa.Column("alert_id", sa.String(36), primary_key=True),
        sa.Column("monitor_id", sa.String(64), sa.ForeignKey("analyst_monitors.monitor_id", ondelete="CASCADE"), nullable=False),
        sa.Column("value", sa.Float(), nullable=False),
        sa.Column("message", sa.String(500), nullable=False),
        _ts("created_at"),
    )
    op.create_index("ix_analyst_alerts_created_at", "analyst_alerts", ["created_at"])
    # Two deterministic demo monitors. No model is involved in evaluating them.
    op.bulk_insert(
        monitors,
        [
            {
                "monitor_id": "escalated_claims",
                "name": "Escalated claims above 250",
                "sql_text": "SELECT count(*) FROM analytics.expenses_v WHERE status = 'Escalated'",
                "scope": "all", "comparison": ">", "threshold": 250.0, "enabled": True,
            },
            {
                "monitor_id": "slow_approval_share",
                "name": "Share of slow approvals above 20%",
                "sql_text": "SELECT round(100.0 * count(*) FILTER (WHERE approval_lag_days > 14) / count(*), 1) FROM analytics.expenses_v",
                "scope": "all", "comparison": ">", "threshold": 20.0, "enabled": True,
            },
        ],
    )


def downgrade() -> None:
    op.drop_index("ix_analyst_alerts_created_at", table_name="analyst_alerts")
    op.drop_table("analyst_alerts")
    op.drop_table("analyst_monitors")
    op.drop_table("analyst_reports")
