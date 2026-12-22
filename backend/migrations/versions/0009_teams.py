"""Immutable organization directory and PostgreSQL scoped read policies."""

from alembic import op
import sqlalchemy as sa

revision = "0009_teams"
down_revision = "0008_provider_refresh"
branch_labels = depends_on = None


def upgrade():
    connection = op.get_bind()
    for table, column in (
        ("policies", "owner_human_id"),
        ("service_credentials", "owner_id"),
        ("merchant_identities", "owner_id"),
    ):
        if connection.execute(
            sa.text(f"SELECT 1 FROM {table} WHERE {column} LIKE 'orgteam:%' LIMIT 1")
        ).first():
            raise RuntimeError(
                "Reserved orgteam: scope exists. Review legacy ownership before upgrading."
            )
    op.create_table(
        "organizations",
        sa.Column("organization_id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), unique=True, nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "teams",
        sa.Column("team_id", sa.String(), primary_key=True),
        sa.Column(
            "organization_id",
            sa.String(),
            sa.ForeignKey("organizations.organization_id"),
            nullable=False,
        ),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("organization_id", "name"),
    )
    if connection.dialect.name != "postgresql":
        return
    ctx = "NULLIF(current_setting('sentinel.scope', true), '')::jsonb"
    role = f"({ctx}->>'role')"
    owner = f"({ctx}->>'owner')"
    human = f"{role} IN ('owner','reviewer')"
    rules = {
        "teams": f"{human} AND team_id={owner}",
        "organizations": "EXISTS (SELECT 1 FROM teams t WHERE t.organization_id=organizations.organization_id)",
        "policies": f"""({human} AND owner_human_id={owner}) OR
         ({role}='agent' AND jsonb_exists({ctx}->'agents',agent_id) AND
           (owner_human_id={owner} OR (owner_human_id NOT LIKE 'orgteam:%' AND {owner}='')))""",
        "merchant_identities": f"{human} AND owner_id={owner}",
        "transactions": "EXISTS (SELECT 1 FROM policies p WHERE p.agent_id=transactions.agent_id)",
    }
    for table in ("decisions", "payments", "review_events", "intelligence_assessments"):
        rules[table] = (
            f"EXISTS (SELECT 1 FROM transactions t WHERE t.request_id={table}.request_id)"
        )
    for table, predicate in rules.items():
        connection.exec_driver_sql(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        connection.exec_driver_sql(
            f"CREATE POLICY service_access ON {table} FOR ALL USING ({role}='service') WITH CHECK ({role}='service')"
        )
        connection.execute(
            sa.text(
                f"CREATE POLICY scoped_reads ON {table} FOR SELECT USING ({predicate})"
            )
        )


def downgrade():
    raise RuntimeError("Restore a verified backup to roll back organization enrollment")
