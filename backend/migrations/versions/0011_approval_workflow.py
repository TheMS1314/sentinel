"""Persist the maker, deadlines and ordered votes on each governed hold."""

from alembic import op
import sqlalchemy as sa

revision = "0011_approval_workflow"
down_revision = "0010_shared_budgets"
branch_labels = depends_on = None


def upgrade():
    op.add_column("decisions", sa.Column("approval_workflow", sa.JSON(), nullable=True))


def downgrade():
    raise RuntimeError("Restore a reviewed backup before removing approval controls")
