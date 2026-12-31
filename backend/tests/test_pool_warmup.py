from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.pool import QueuePool

from app.core.settings import database_options, warm_database_pool


def test_pool_recycle_is_independent_of_checkout_health(monkeypatch):
    monkeypatch.delenv("SENTINEL_DB_RECYCLE_SECONDS", raising=False)
    url = "postgresql:///sentinel"
    assert database_options(url)["pool_recycle"] == 300
    monkeypatch.setenv("SENTINEL_DB_RECYCLE_SECONDS", "0")
    options = database_options(url)
    assert options["pool_recycle"] == -1
    assert options["pool_pre_ping"] is True
    monkeypatch.setenv("SENTINEL_DB_RECYCLE_SECONDS", "-1")
    with pytest.raises(RuntimeError, match="RECYCLE_SECONDS"):
        database_options(url)


@pytest.mark.parametrize("fail", [False, True])
def test_pool_warmup_holds_distinct_sessions_then_releases_all(monkeypatch, fail):
    engine = create_engine(
        "sqlite://", poolclass=QueuePool, pool_size=3, max_overflow=1
    )
    target = SimpleNamespace(
        dialect=SimpleNamespace(name="postgresql"),
        pool=engine.pool,
        connect=engine.connect,
    )
    seen = []

    @event.listens_for(engine, "before_cursor_execute")
    def observe(*args):
        seen.append(engine.pool.checkedout())
        if fail and len(seen) == 2:
            raise RuntimeError("probe failed")

    try:
        monkeypatch.delenv("SENTINEL_DB_WARM_CONNECTIONS", raising=False)
        warm_database_pool(target)
        monkeypatch.setenv("SENTINEL_DB_WARM_CONNECTIONS", "4")
        with pytest.raises(RuntimeError, match="WARM_CONNECTIONS"):
            warm_database_pool(target)
        assert not seen
        monkeypatch.setenv("SENTINEL_DB_WARM_CONNECTIONS", "3")
        if fail:
            with pytest.raises(RuntimeError, match="probe failed"):
                warm_database_pool(target)
            assert seen == [1, 2]
        else:
            warm_database_pool(target)
            assert seen == [1, 2, 3]
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


def test_prepared_reuse_verified_for_each_session(monkeypatch):
    from unittest.mock import MagicMock

    monkeypatch.setenv("SENTINEL_VERIFY_PREPARED", "1")
    monkeypatch.setenv("SENTINEL_DB_WARM_CONNECTIONS", "2")
    engine = MagicMock()
    engine.dialect.name = "postgresql"
    engine.dialect.driver = "psycopg"
    engine.pool.size.return_value = 2
    conn = engine.connect.return_value.__enter__.return_value
    conn.exec_driver_sql.return_value.scalar_one.side_effect = [1] * 15 + [False]
    with pytest.raises(RuntimeError, match="reuse not observed"):
        warm_database_pool(engine)
    assert engine.connect.call_count == 2
    assert "pg_prepared_statements" in conn.exec_driver_sql.call_args.args[0]
    monkeypatch.setenv("SENTINEL_DB_WARM_CONNECTIONS", "0")
    with pytest.raises(RuntimeError, match="requires warm"):
        warm_database_pool(engine)


def test_extended_protocol_scope_is_bound_locally():
    from unittest.mock import MagicMock
    import json
    from app.models.db import bind_database_scope

    connection = MagicMock()
    connection.dialect.name = "postgresql"
    connection.dialect.driver = "psycopg"
    reader = SimpleNamespace(role="owner", owner_id="tenant'quoted", agent_ids=["a"])
    bind_database_scope(
        SimpleNamespace(info={"reader": reader}),
        SimpleNamespace(nested=False),
        connection,
    )
    sql, params = connection.execute.call_args.args
    assert str(sql) == "SELECT set_config('sentinel.scope', :scope, true)"
    assert json.loads(params["scope"]) == {
        "role": "owner",
        "owner": reader.owner_id,
        "agents": ["a"],
    }


@pytest.mark.parametrize("returned, expected", [("id", 1), (None, 0), ("other", None)])
def test_claim_uses_returned_request_even_when_rowcount_is_unknown(returned, expected):
    from unittest.mock import MagicMock
    from app.core.orchestrator import _claim_payment

    db = MagicMock()
    db.bind.dialect.name = "postgresql"
    result = db.execute.return_value
    result.rowcount = -1
    result.scalar_one_or_none.return_value = returned
    payment = SimpleNamespace(request_id="id")
    if expected is None:
        with pytest.raises(RuntimeError, match="mismatch"):
            _claim_payment(db, payment)
    else:
        assert _claim_payment(db, payment) == expected
    result.scalar_one_or_none.assert_called_once_with()
