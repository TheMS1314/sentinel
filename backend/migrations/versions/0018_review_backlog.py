"""Index unresolved holds for monitoring without indexing closed decisions."""

import sqlalchemy as sa
from alembic import op

revision = "0018_review_backlog"
down_revision = "0017_risk_observations"
branch_labels = depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.create_index(
            "ix_decisions_open_holds",
            "decisions",
            ["request_id"],
            postgresql_where=sa.text("verdict = 'HOLD' AND human_override IS NULL"),
        )


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.drop_index("ix_decisions_open_holds", table_name="decisions")
