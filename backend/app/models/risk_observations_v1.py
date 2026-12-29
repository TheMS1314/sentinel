"""Frozen PostgreSQL behavioral history projection for revision 0017."""

import sqlalchemy as sa


def table(metadata):
    observations = sa.Table(
        "risk_observations",
        metadata,
        sa.Column("transaction_id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("agent_id", sa.String, nullable=False),
        sa.Column("requested_at_iso", sa.String, nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("requested_at_hour", sa.Integer, nullable=False),
        sa.Column("merchant_name", sa.String, nullable=False),
        sa.Column("merchant_category", sa.String, nullable=False),
        sa.Index(
            "ix_risk_observations_recent",
            "agent_id",
            "requested_at_iso",
            "transaction_id",
        ),
    )
    if "payments" in metadata.tables:
        observations.add_is_dependent_on(metadata.tables["payments"])
    sa.event.listen(observations, "after_create", install)
    return observations


def install(target, conn, **kwargs):
    if conn.dialect.name != "postgresql":
        return
    schema = conn.dialect.identifier_preparer.quote_identifier(
        conn.exec_driver_sql("SELECT current_schema()").scalar_one()
    )
    # Transactions are immutable for the runtime. Only payment state changes
    # membership. Block payment writes through backfill and trigger installation.
    conn.exec_driver_sql("LOCK TABLE payments IN SHARE ROW EXCLUSIVE MODE")
    project = """
        INSERT INTO risk_observations
            (transaction_id, agent_id, requested_at_iso, amount, requested_at_hour,
             merchant_name, merchant_category)
        SELECT t.id, t.agent_id, t.requested_at_iso, t.amount, t.requested_at_hour,
               t.merchant_name, t.merchant_category
        FROM transactions t
    """
    states = "('created', 'mock', 'captured')"
    conn.exec_driver_sql(
        project + f" JOIN payments p USING(request_id) WHERE p.state IN {states}"
    )
    conn.exec_driver_sql(f"""
        CREATE FUNCTION maintain_risk_observations() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, {schema}, pg_temp
        AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND OLD.request_id = NEW.request_id
               AND (OLD.state IN {states}) = (NEW.state IN {states}) THEN
                RETURN NULL;
            END IF;
            IF TG_OP <> 'INSERT' AND OLD.state IN {states} THEN
                DELETE FROM risk_observations o USING transactions t
                WHERE t.request_id = OLD.request_id AND o.transaction_id = t.id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Missing prior behavioral observation' USING ERRCODE='23514';
                END IF;
            END IF;
            IF TG_OP <> 'DELETE' AND NEW.state IN {states} THEN
                {project} WHERE t.request_id = NEW.request_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Missing source transaction' USING ERRCODE='23514';
                END IF;
            END IF;
            RETURN NULL;
        END $$
    """)
    conn.exec_driver_sql(
        "REVOKE ALL ON FUNCTION maintain_risk_observations() FROM PUBLIC"
    )
    conn.exec_driver_sql("""
        CREATE TRIGGER risk_observations_change
        AFTER INSERT OR DELETE OR UPDATE OF request_id, state ON payments
        FOR EACH ROW EXECUTE FUNCTION maintain_risk_observations()
    """)
    conn.exec_driver_sql("ALTER TABLE risk_observations ENABLE ROW LEVEL SECURITY")
    # The service predicate is constant for one statement. An uncorrelated
    # subquery evaluates it once per execution, even for a reused plan. As a
    # per-row comparison PostgreSQL underestimates visible rows and may sort
    # the entire agent history before applying the 200-row limit.
    conn.exec_driver_sql("""
        CREATE POLICY service_access ON risk_observations FOR SELECT USING
        ((SELECT (NULLIF(current_setting('sentinel.scope',true),'')::jsonb->>'role')='service'))
    """)
