"""Check the service role once per exposure and velocity query."""

from alembic import op

from app.models.exposure_v3 import set_service_policy

revision = "0021_exposure_scope"
down_revision = "0020_payment_writes"
branch_labels = depends_on = None


def upgrade():
    for name in ("payment_exposure", "attempt_minutes"):
        set_service_policy(op.get_bind(), name, once=True)


def downgrade():
    for name in ("payment_exposure", "attempt_minutes"):
        set_service_policy(op.get_bind(), name, once=False)
