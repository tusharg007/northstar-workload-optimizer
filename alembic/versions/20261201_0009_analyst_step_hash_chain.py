"""Hash-chain every analyst step so a tampered audit trail is detectable.

Revision ID: 20261201_0009
Revises: 20261201_0008
"""

from typing import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "20261201_0009"
down_revision: str | None = "20261201_0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("analyst_steps") as batch:
        batch.add_column(sa.Column("step_hash", sa.String(64)))


def downgrade() -> None:
    with op.batch_alter_table("analyst_steps") as batch:
        batch.drop_column("step_hash")
