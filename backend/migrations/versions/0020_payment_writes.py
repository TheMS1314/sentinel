"""Reuse the transaction read and retain one state-leading payment index."""

import sqlalchemy as sa
from alembic import op
from app.models.exposure_v2 import replace_trigger

revision = "0020_payment_writes"
down_revision = "0019_transaction_scope"
branch_labels = depends_on = None


def upgrade():
    conn = op.get_bind()
    indexes = {
        i["name"]: i["column_names"] for i in sa.inspect(conn).get_indexes("payments")
    }
    if indexes.get("ix_payment_recovery") != ["state", "updated_at"]:
        raise RuntimeError("Expected payment recovery index before migration")
    if "ix_payments_state" in indexes:
        op.drop_index("ix_payments_state", table_name="payments")
    if conn.dialect.name == "postgresql":
        replace_trigger(conn, reuse=True)


def downgrade():
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        replace_trigger(conn, reuse=False)
    op.create_index("ix_payments_state", "payments", ["state"])
