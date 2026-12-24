"""Append-only operator attestations for fully delivered test orders."""

import sqlalchemy as sa
from alembic import op

revision = "0015_delivery_receipts"
down_revision = "0014_finance_scan"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "delivery_receipts",
        sa.Column(
            "request_id",
            sa.String,
            sa.ForeignKey("payments.request_id"),
            primary_key=True,
        ),
        sa.Column("receipt_id", sa.String, unique=True, nullable=False),
        sa.Column("order_id", sa.String, unique=True, nullable=False),
        sa.Column("merchant_id", sa.String, nullable=False),
        sa.Column("gross_paise", sa.BigInteger, nullable=False),
        sa.Column("evidence_sha256", sa.String, unique=True, nullable=False),
        sa.Column("actor", sa.String, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.CheckConstraint(
            "gross_paise > 0 AND length(merchant_id)>0 AND length(evidence_sha256)=64"
        ),
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE delivery_receipts ENABLE ROW LEVEL SECURITY")
        service = "(NULLIF(current_setting('sentinel.scope',true),'')::jsonb->>'role')='service'"
        op.execute(
            f"CREATE POLICY service_access ON delivery_receipts FOR ALL USING ({service}) WITH CHECK ({service})"
        )
        op.execute(
            "CREATE POLICY scoped_reads ON delivery_receipts FOR SELECT USING (false)"
        )


def downgrade():
    raise RuntimeError("Preserve delivery evidence and restore a reconciled backup")
