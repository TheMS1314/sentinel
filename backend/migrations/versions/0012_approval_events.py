"""Durable approval notifications. Payload and routing are immutable."""

from alembic import op
import sqlalchemy as sa

revision = "0012_approval_events"
down_revision = "0011_approval_workflow"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "approval_deliveries",
        sa.Column("event_id", sa.String(), primary_key=True),
        sa.Column("request_id", sa.String(), nullable=False),
        sa.Column("destination", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(), nullable=False),
        sa.Column("lease_token", sa.String()),
        sa.Column("lease_expires_at", sa.DateTime()),
        sa.Column("last_error", sa.String()),
        sa.Column("delivered_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_approval_due",
        "approval_deliveries",
        ["destination", "state", "next_attempt_at"],
    )
    op.create_index("ix_approval_request", "approval_deliveries", ["request_id"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE approval_deliveries ENABLE ROW LEVEL SECURITY")
        service = "(NULLIF(current_setting('sentinel.scope',true),'')::jsonb->>'role') = 'service'"
        op.execute(
            f"CREATE POLICY service_access ON approval_deliveries FOR ALL USING ({service}) WITH CHECK ({service})"
        )
        op.execute(
            "CREATE POLICY scoped_reads ON approval_deliveries FOR SELECT USING (false)"
        )


def downgrade():
    raise RuntimeError(
        "Restore a reviewed backup before removing pending notifications"
    )
