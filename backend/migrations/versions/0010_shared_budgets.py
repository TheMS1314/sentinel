"""Shared budget plans are visible only to trusted service sessions."""

from alembic import op
import sqlalchemy as sa

revision = "0010_shared_budgets"
down_revision = "0009_teams"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "budget_plans",
        sa.Column(
            "organization_id",
            sa.String(),
            sa.ForeignKey("organizations.organization_id"),
            primary_key=True,
        ),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("limits", sa.JSON(), nullable=False),
        sa.Column("published_by", sa.String(), nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_policies_owner_agent", "policies", ["owner_human_id", "agent_id"]
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE budget_plans ENABLE ROW LEVEL SECURITY")
        service = "(NULLIF(current_setting('sentinel.scope',true),'')::jsonb->>'role') = 'service'"
        op.execute(
            f"CREATE POLICY service_access ON budget_plans FOR ALL USING ({service}) WITH CHECK ({service})"
        )
        op.execute(
            "CREATE POLICY scoped_reads ON budget_plans FOR SELECT USING (false)"
        )


def downgrade():
    raise RuntimeError("Restore a reviewed backup before removing spending limits")
