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
