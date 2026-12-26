"""Backfill per-agent exposure and install transactional maintenance."""

from alembic import op
import sqlalchemy as sa
from app.models.exposure_v1 import table

revision = "0016_payment_exposure"
down_revision = "0015_delivery_receipts"
branch_labels = depends_on = None


def upgrade():
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        table(sa.MetaData()).create(conn)


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER payment_exposure_change ON payments")
        op.execute("DROP FUNCTION maintain_payment_exposure()")
        op.drop_table("payment_exposure")
