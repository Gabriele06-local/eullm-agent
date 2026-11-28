"""Anomalous spending (spikes.py): when a newsroom's automatic work was
paused for a spike, when the operators were told, the numbers, and when an
operator resumed it. Written by the owner connection only.

Revision ID: 0054
Revises: 0053
"""

from alembic import op

revision = "0054"
down_revision = "0053"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE editor.tenants
            ADD COLUMN IF NOT EXISTS spend_paused_at timestamptz,
            ADD COLUMN IF NOT EXISTS spend_told_at timestamptz,
            ADD COLUMN IF NOT EXISTS spend_spike jsonb,
            ADD COLUMN IF NOT EXISTS spend_resumed_at timestamptz;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE editor.tenants
            DROP COLUMN spend_paused_at, DROP COLUMN spend_told_at, DROP COLUMN spend_spike,
            DROP COLUMN spend_resumed_at;
        """
    )
