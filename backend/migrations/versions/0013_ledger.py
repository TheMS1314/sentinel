"""Install payment journal and record the opening position without inventing history."""

from alembic import op
import sqlalchemy as sa
from app.models.ledger_v1 import tables, bucket

revision = "0013_ledger"
down_revision = "0012_approval_events"
branch_labels = depends_on = None


def upgrade():
    db = op.get_bind()
    pg = db.dialect.name == "postgresql"
    if pg:
        db.exec_driver_sql("LOCK TABLE payments IN SHARE ROW EXCLUSIVE MODE")
    account = bucket("state")
    if db.exec_driver_sql(
        f"SELECT 1 FROM payments WHERE amount_paise <= 0 OR {account} IS NULL LIMIT 1"
    ).first():
        raise RuntimeError(
            "Review invalid legacy payment amounts or states before migration"
        )
    lines, journal = tables(sa.MetaData())
    lines.create(db)
    journal.create(db)
    now = "timezone('UTC',clock_timestamp())" if pg else "CURRENT_TIMESTAMP"
    db.exec_driver_sql(f"""INSERT INTO ledger_transfers
    (request_id,kind,debit,credit,amount_paise,reference,created_at)
    SELECT request_id,'opening',{account},'available',amount_paise,order_id,{now}
    FROM payments WHERE {account} <> 'available'""")


def downgrade():
    raise RuntimeError("Restore a reconciled backup with all writers stopped")
