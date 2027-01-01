"""Evaluate the transaction service visibility check once per statement."""

from alembic import op

revision = "0019_transaction_scope"
down_revision = "0018_review_backlog"
branch_labels = depends_on = None

# The role is transaction local, never part of the stored plan. Preserve the
# separate scoped_reads policy and the original write-time WITH CHECK.
_SERVICE = (
    "(NULLIF(current_setting('sentinel.scope',true),'')::jsonb->>'role')='service'"
)


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            f"ALTER POLICY service_access ON transactions USING ((SELECT {_SERVICE}))"
        )


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"ALTER POLICY service_access ON transactions USING ({_SERVICE})")
