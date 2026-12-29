"""Maintain a transactionally consistent index of approved behavioral observations."""

from alembic import op
import sqlalchemy as sa
from app.models.risk_observations_v1 import table

revision = "0017_risk_observations"
down_revision = "0016_payment_exposure"
branch_labels = depends_on = None


def upgrade():
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        table(sa.MetaData()).create(conn)


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER risk_observations_change ON payments")
        op.execute("DROP FUNCTION maintain_risk_observations()")
        op.drop_table("risk_observations")
