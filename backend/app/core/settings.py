"""Small validated runtime limits. Invalid configuration fails startup, not a payment."""

import os
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from sqlalchemy.engine import make_url


def integer(name, default, minimum=1, maximum=1000000):
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{name} must be between {minimum} and {maximum}")
    return value


def database_options(url):
    if url.startswith("sqlite"):
        return {
            "pool_pre_ping": True,
            "hide_parameters": True,
            "connect_args": {"check_same_thread": False, "timeout": 5},
        }
    parsed = make_url(url)
    # Keep schema-selection options used by isolated migration tests.
    options = str(parsed.query.get("options", ""))
    options += " -c timezone=UTC"
    for key, env, default in (
        ("statement_timeout", "SENTINEL_DB_STATEMENT_MS", 10000),
        ("lock_timeout", "SENTINEL_DB_LOCK_MS", 2000),
        ("idle_in_transaction_session_timeout", "SENTINEL_DB_IDLE_MS", 15000),
    ):
        options += f" -c {key}={integer(env, default, maximum=120000)}"
    return {
        "pool_pre_ping": True,
        "hide_parameters": True,
        "pool_size": integer("SENTINEL_DB_POOL_SIZE", 10, maximum=100),
        "max_overflow": integer("SENTINEL_DB_OVERFLOW", 0, minimum=0, maximum=100),
        "pool_timeout": integer("SENTINEL_DB_POOL_TIMEOUT_SECONDS", 3, maximum=30),
        "pool_recycle": integer(
            "SENTINEL_DB_RECYCLE_SECONDS", 300, minimum=0, maximum=86400
        )
        or -1,
        "pool_use_lifo": True,
        "connect_args": {"connect_timeout": 3, "options": options},
    }


def warm_database_pool(engine):
    """Reserve distinct connections before serving, releasing all on partial failure."""
    if engine.dialect.name != "postgresql":
        return
    count = integer(
        "SENTINEL_DB_WARM_CONNECTIONS", 0, minimum=0, maximum=engine.pool.size()
    )
    verify = integer("SENTINEL_VERIFY_PREPARED", 0, minimum=0, maximum=1)
    if verify and (not count or engine.dialect.driver != "psycopg"):
        raise RuntimeError("Prepared pilot requires warm psycopg 3 connections")
    with ExitStack() as stack:
        for _ in range(count):
            connection = stack.enter_context(engine.connect())
            connection.exec_driver_sql("SELECT 1").scalar_one()
            if verify:
                # The driver prepares on the sixth execution by default.
                for _ in range(6):
                    connection.exec_driver_sql("SELECT 1").scalar_one()
                if not connection.exec_driver_sql(
                    "SELECT EXISTS (SELECT FROM pg_prepared_statements "
                    "WHERE statement = 'SELECT 1' AND generic_plans > 1)"
                ).scalar_one():
                    raise RuntimeError("Prepared statement reuse not observed")


def deployment_dispatch_paused():
    """Keep the restore fence outside the database being recovered."""
    return bool(integer("SENTINEL_DISPATCH_PAUSED", 0, minimum=0, maximum=1))


def dispatch_deadline():
    return datetime.now(timezone.utc) + timedelta(
        seconds=integer("SENTINEL_APPROVAL_TTL_SECONDS", 300, minimum=30, maximum=3600)
    )


def validate_production_transport(database_url, redis_url):
    database = make_url(database_url)
    if database.query.get("sslmode") != "verify-full" or not database.query.get(
        "sslrootcert"
    ):
        raise RuntimeError(
            "Production PostgreSQL requires sslmode=verify-full and an explicit CA file"
        )
    from urllib.parse import urlsplit, parse_qs

    redis = urlsplit(redis_url)
    if redis.scheme != "rediss" or not redis.password:
        raise RuntimeError("Production Redis requires authenticated rediss transport")
    options = parse_qs(redis.query)
    if options.get("ssl_check_hostname", ["true"])[0].lower() not in (
        "true",
        "1",
        "yes",
    ):
        raise RuntimeError("Redis TLS hostname verification must remain enabled")
    if options.get("ssl_cert_reqs", ["required"])[0] not in ("required", "2"):
        raise RuntimeError("Redis TLS certificate validation must remain required")
