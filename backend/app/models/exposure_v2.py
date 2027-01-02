"""Payment trigger revision 0020. Preserve the original on downgrade."""

import sqlalchemy as sa
from app.models import exposure_v1


def table(metadata):
    exposure = exposure_v1.table(metadata)
    sa.event.listen(exposure, "after_create", install)
    return exposure


def install(target, conn, **kwargs):
    if conn.dialect.name == "postgresql":
        replace_trigger(conn, reuse=True)


def replace_trigger(conn, *, reuse):
    schema = conn.dialect.identifier_preparer.quote_identifier(
        conn.exec_driver_sql("SELECT current_schema()").scalar_one()
    )
    # OLD and NEW budget days can differ even when the source is unchanged.
    # Only reuse the immutable transaction fields, never the resolved day.
    condition = (
        "TG_OP = 'INSERT' OR OLD.request_id IS DISTINCT FROM NEW.request_id"
        if reuse
        else "TRUE"
    )
    conn.exec_driver_sql(f"""
        CREATE OR REPLACE FUNCTION maintain_payment_exposure() RETURNS trigger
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
                IF {condition} THEN
                    SELECT agent_id, left(requested_at_iso,10) INTO STRICT agent, original_day
                      FROM transactions WHERE request_id = NEW.request_id;
                END IF;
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
