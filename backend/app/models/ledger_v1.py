"""Frozen schema for revision 0013. Add future changes in a new revision."""

import sqlalchemy as sa


def tables(metadata):
    lines = sa.Table(
        "settlement_lines",
        metadata,
        sa.Column("line_id", sa.String, primary_key=True),
        sa.Column("request_id", sa.String, nullable=False, index=True),
        sa.Column("order_id", sa.String, nullable=False),
        sa.Column("gross_paise", sa.BigInteger, nullable=False),
        sa.Column("refunded_paise", sa.BigInteger, nullable=False),
        sa.Column("refund_delta", sa.BigInteger, nullable=False),
        sa.Column("status", sa.String, nullable=False, index=True),
        sa.Column("actor", sa.String, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.CheckConstraint(
            "gross_paise > 0 AND refunded_paise >= 0 AND refund_delta BETWEEN 0 AND refunded_paise AND (refund_delta = 0 OR (status='matched' AND refunded_paise <= gross_paise))"
        ),
    )
    journal = sa.Table(
        "ledger_transfers",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("request_id", sa.String, nullable=False, index=True),
        sa.Column("kind", sa.String, nullable=False),
        sa.Column("debit", sa.String, nullable=False),
        sa.Column("credit", sa.String, nullable=False),
        sa.Column("amount_paise", sa.BigInteger, nullable=False),
        sa.Column("reference", sa.String),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.CheckConstraint("amount_paise > 0 AND debit <> credit"),
    )
    journal.add_is_dependent_on(lines)
    if "payments" in metadata.tables:
        journal.add_is_dependent_on(metadata.tables["payments"])
    sa.event.listen(journal, "after_create", install)
    return lines, journal


def bucket(state):
    return f"""CASE WHEN {state} IN ('failed','cancelled','expired') THEN 'available'
    WHEN {state} IN ('pending','processing','created','unknown') THEN 'reserved'
    WHEN {state} IN ('captured','mock') THEN {state} ELSE NULL END"""


def install(table, conn, **kwargs):
    pg = conn.dialect.name == "postgresql"
    now = "timezone('UTC',clock_timestamp())" if pg else "CURRENT_TIMESTAMP"
    target = bucket("NEW.state")
    source = bucket("OLD.state")
    columns = "(request_id,kind,debit,credit,amount_paise,reference,created_at)"
    operations = [
        (
            "reserve",
            "INSERT",
            "payments",
            "TRUE",
            f"NEW.request_id,NEW.state,{target},'available',NEW.amount_paise,NEW.order_id,{now}",
            f"{target} <> 'available' OR {target} IS NULL",
        ),
        (
            "transition",
            "UPDATE OF state",
            "payments",
            "OLD.state <> NEW.state",
            f"NEW.request_id,NEW.state,{target},{source},NEW.amount_paise,NEW.order_id,{now}",
            f"{source} <> {target} OR {target} IS NULL OR {source} IS NULL",
        ),
        (
            "refund",
            "INSERT",
            "settlement_lines",
            "NEW.status = 'matched'",
            f"NEW.request_id,'refund','refunded','captured',NEW.refund_delta,NEW.line_id,{now}",
            "NEW.refund_delta > 0",
        ),
    ]
    for name, action, origin, condition, values, where in operations:
        insert = f"INSERT INTO ledger_transfers {columns} SELECT {values} WHERE {where}"
        guard = ""
        if name == "refund":
            match = """SELECT 1 FROM payments WHERE request_id=NEW.request_id
                AND order_id=NEW.order_id AND state='captured'
                AND amount_paise=NEW.gross_paise"""
            invalid = """NEW.refunded_paise > NEW.gross_paise OR
                NEW.refunded_paise <> NEW.refund_delta + (
                    SELECT COALESCE(SUM(amount_paise),0) FROM ledger_transfers
                    WHERE request_id=NEW.request_id AND kind='refund')"""
            if pg:
                guard = f"""PERFORM 1 FROM payments WHERE request_id=NEW.request_id FOR UPDATE;
                    IF NOT EXISTS ({match}) OR {invalid} THEN
                    RAISE EXCEPTION 'Inconsistent settlement' USING ERRCODE='23514';
                    END IF;"""
            else:
                guard = f"""SELECT RAISE(ABORT,'Inconsistent settlement')
                    WHERE NOT EXISTS ({match}) OR {invalid};"""
        if pg:
            schema = conn.dialect.identifier_preparer.quote_identifier(
                conn.exec_driver_sql("SELECT current_schema()").scalar_one()
            )
            conn.exec_driver_sql(f"""CREATE FUNCTION ledger_{name}() RETURNS trigger
              LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, {schema}, pg_temp
              AS $$ BEGIN {guard} {insert}; RETURN NEW; END $$""")
            conn.exec_driver_sql(f"REVOKE ALL ON FUNCTION ledger_{name}() FROM PUBLIC")
            conn.exec_driver_sql(f"""CREATE TRIGGER ledger_{name} AFTER {action} ON {origin}
              FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION ledger_{name}()""")
        else:
            conn.exec_driver_sql(
                f"CREATE TRIGGER ledger_{name} AFTER {action} ON {origin} WHEN {condition} BEGIN {guard} {insert}; END"
            )
    if pg:
        for name in ("settlement_lines", "ledger_transfers"):
            conn.exec_driver_sql(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
            predicate = "(NULLIF(current_setting('sentinel.scope',true),'')::jsonb->>'role')='service'"
            conn.exec_driver_sql(
                f"CREATE POLICY service_access ON {name} FOR ALL USING ({predicate}) WITH CHECK ({predicate})"
            )
            conn.exec_driver_sql(
                f"CREATE POLICY scoped_reads ON {name} FOR SELECT USING (false)"
            )
