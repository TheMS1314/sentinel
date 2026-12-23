"""Durable checkpoint for bounded reconciliation passes."""

import sqlalchemy as sa
from alembic import op

revision = "0014_finance_scan"
down_revision = "0013_ledger"
branch_labels = depends_on = None
depends_on = None


def upgrade():
    op.create_table(
        "finance_scan",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.CheckConstraint("id = 1"),
        sa.Column("after_id", sa.String),
        sa.Column("through_id", sa.String),
        sa.Column("started_at", sa.DateTime, nullable=False),
        sa.Column("checked_at", sa.DateTime, nullable=False),
        sa.Column("completed_at", sa.DateTime),
        sa.Column("checked", sa.BigInteger, nullable=False),
        sa.Column("flagged", sa.BigInteger, nullable=False),
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE finance_scan ENABLE ROW LEVEL SECURITY")
        service = "(NULLIF(current_setting('sentinel.scope',true),'')::jsonb->>'role')='service'"
        op.execute(
            f"CREATE POLICY service_access ON finance_scan FOR ALL USING ({service}) WITH CHECK ({service})"
        )
        op.execute(
            "CREATE POLICY scoped_reads ON finance_scan FOR SELECT USING (false)"
        )


def downgrade():
    op.drop_table("finance_scan")
