"""Frozen payment and velocity projections for revision 0016. PostgreSQL only."""

import sqlalchemy as sa


def table(metadata):
    exposure = sa.Table(
        "payment_exposure",
        metadata,
        sa.Column("agent_id", sa.String, primary_key=True),
        sa.Column("budget_day", sa.String, primary_key=True),
        sa.Column("state", sa.String, primary_key=True),
        sa.Column("amount_paise", sa.Numeric(38, 0), nullable=False),
        sa.CheckConstraint("amount_paise >= 0"),
    )
    if "payments" in metadata.tables:
        exposure.add_is_dependent_on(metadata.tables["payments"])
    sa.event.listen(exposure, "after_create", install)
    return exposure


def install(target, conn, **kwargs):
    if conn.dialect.name != "postgresql":
        return
    schema = conn.dialect.identifier_preparer.quote_identifier(
        conn.exec_driver_sql("SELECT current_schema()").scalar_one()
    )
    conn.exec_driver_sql("LOCK TABLE payments IN SHARE ROW EXCLUSIVE MODE")
    conn.exec_driver_sql("""
        INSERT INTO payment_exposure
        SELECT t.agent_id, coalesce(p.budget_day, left(t.requested_at_iso,10)),
               p.state, sum(p.amount_paise)
        FROM payments p JOIN transactions t USING(request_id)
        GROUP BY 1,2,3
    """)
    # Runtime transactions are immutable. State and day can both change,
    # including during recovery. Never silently subtract from a missing row.
    conn.exec_driver_sql(f"""
        CREATE FUNCTION maintain_payment_exposure() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, {schema}, pg_temp
        AS $$
        DECLARE agent text; original_day text;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                SELECT agent_id, left(requested_at_iso,10) INTO STRICT agent, original_day
                  FROM transactions WHERE request_id = OLD.request_id;
                UPDATE payment_exposure SET amount_paise = amount_paise - OLD.amount_paise
                  WHERE agent_id = agent AND budget_day = coalesce(OLD.budget_day,original_day)
                    AND state = OLD.state;
                IF NOT FOUND THEN RAISE EXCEPTION 'Missing payment exposure'; END IF;
            END IF;
            IF TG_OP <> 'DELETE' THEN
                SELECT agent_id, left(requested_at_iso,10) INTO STRICT agent, original_day
                  FROM transactions WHERE request_id = NEW.request_id;
                INSERT INTO payment_exposure VALUES
                    (agent,coalesce(NEW.budget_day,original_day),NEW.state,NEW.amount_paise)
                ON CONFLICT (agent_id,budget_day,state) DO UPDATE
                    SET amount_paise = payment_exposure.amount_paise + excluded.amount_paise;
            END IF;
            RETURN NULL;
        END $$
    """)
    conn.exec_driver_sql(
        "REVOKE ALL ON FUNCTION maintain_payment_exposure() FROM PUBLIC"
    )
    conn.exec_driver_sql("""
        CREATE TRIGGER payment_exposure_change
        AFTER INSERT OR DELETE OR UPDATE OF request_id, state, budget_day, amount_paise ON payments
        FOR EACH ROW EXECUTE FUNCTION maintain_payment_exposure()
    """)
    conn.exec_driver_sql("ALTER TABLE payment_exposure ENABLE ROW LEVEL SECURITY")
    conn.exec_driver_sql("""
        CREATE POLICY service_access ON payment_exposure FOR SELECT USING
        ((NULLIF(current_setting('sentinel.scope',true),'')::jsonb->>'role')='service')
    """)
    conn.exec_driver_sql(
        "CREATE POLICY scoped_reads ON payment_exposure FOR SELECT USING (false)"
    )


def attempts_table(metadata):
    attempts = sa.Table(
        "attempt_minutes",
        metadata,
        sa.Column("agent_id", sa.String, primary_key=True),
        sa.Column("minute", sa.String, primary_key=True),
        sa.Column("attempts", sa.BigInteger, nullable=False),
        sa.CheckConstraint("attempts >= 0"),
    )
    if "transactions" in metadata.tables:
        attempts.add_is_dependent_on(metadata.tables["transactions"])
    sa.event.listen(attempts, "after_create", install_attempts)
    return attempts


def install_attempts(target, conn, **kwargs):
    if conn.dialect.name != "postgresql":
        return
    schema = conn.dialect.identifier_preparer.quote_identifier(
        conn.exec_driver_sql("SELECT current_schema()").scalar_one()
    )
    conn.exec_driver_sql("LOCK TABLE transactions IN SHARE ROW EXCLUSIVE MODE")
    conn.exec_driver_sql("""
        INSERT INTO attempt_minutes
        SELECT agent_id,left(requested_at_iso,16),count(*) FROM transactions GROUP BY 1,2
    """)
    conn.exec_driver_sql(f"""
        CREATE FUNCTION maintain_attempt_minutes() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, {schema}, pg_temp
        AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                UPDATE attempt_minutes SET attempts = attempts - 1
                  WHERE agent_id=OLD.agent_id AND minute=left(OLD.requested_at_iso,16);
                IF NOT FOUND THEN RAISE EXCEPTION 'Missing attempt count'; END IF;
            END IF;
            IF TG_OP <> 'DELETE' THEN
                INSERT INTO attempt_minutes VALUES (NEW.agent_id,left(NEW.requested_at_iso,16),1)
                ON CONFLICT (agent_id,minute) DO UPDATE SET attempts=attempt_minutes.attempts+1;
            END IF;
            RETURN NULL;
        END $$
    """)
    conn.exec_driver_sql(
        "REVOKE ALL ON FUNCTION maintain_attempt_minutes() FROM PUBLIC"
    )
    conn.exec_driver_sql("""
        CREATE TRIGGER attempt_minutes_change
        AFTER INSERT OR DELETE OR UPDATE OF agent_id,requested_at_iso ON transactions
        FOR EACH ROW EXECUTE FUNCTION maintain_attempt_minutes()
    """)
    conn.exec_driver_sql("ALTER TABLE attempt_minutes ENABLE ROW LEVEL SECURITY")
    conn.exec_driver_sql("""
        CREATE POLICY service_access ON attempt_minutes FOR SELECT USING
        ((NULLIF(current_setting('sentinel.scope',true),'')::jsonb->>'role')='service')
    """)
    conn.exec_driver_sql(
        "CREATE POLICY scoped_reads ON attempt_minutes FOR SELECT USING (false)"
    )
