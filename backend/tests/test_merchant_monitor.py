import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

from app.ops import merchant_monitor as monitor
from test_merchant_identity import db as db, identity
from test_intelligence import make_policy


@pytest.fixture
def directory(db):
    policy = make_policy(db)
    row = identity(db, policy, domain="example.com")
    with closing(sqlite3.connect(":memory:")) as store:
        yield store, policy.owner_human_id, row


def demo():
    return monitor.read(
        Path(__file__).parents[1] / "examples" / "merchant-refresh.json"
    )


def run(store, owner, domain="example.com"):
    return list(monitor.monitor(store, owner, [domain], fixture=demo()))[0]


def test_exact_owner_active_unique(db, directory):
    store, owner, row = directory
    assert monitor.resolve(owner, "shop.example.com") is None
    assert monitor.resolve("someone_else", "example.com") is None
    identity(db, make_policy(db), domain="example.com")
    assert monitor.resolve(owner, "example.com") == (row.merchant_id, 1)
    identity(db, make_policy(db, owner), domain="example.com")
    assert run(store, owner)["status"] == "unresolved"
    row.active = False
    db.commit()
    assert monitor.resolve(owner, "example.com")[0] != row.merchant_id


def test_cadence_and_version_fence(db, directory, monkeypatch):
    store, owner, row = directory
    assert [monitor.period(date(2026, 1, d)) for d in [1, 7, 8, 15, 22, 31]] == [
        "2026-01-1",
        "2026-01-1",
        "2026-01-2",
        "2026-01-3",
        "2026-01-4",
        "2026-01-4",
    ]
    monkeypatch.setattr(monitor, "period", lambda now: "1")
    assert run(store, owner, "EXAMPLE.COM.")["new_leads"] == 2
    assert run(store, owner)["cached"]
    monkeypatch.setattr(monitor, "period", lambda now: "2")
    assert run(store, owner)["new_leads"] == 0
    row.version += 1
    db.commit()
    assert run(store, owner)["status"] == "identity_changed"
    monkeypatch.setattr(monitor, "period", lambda now: "3")
    assert run(store, owner)["new_leads"] == 2
    reports = store.execute("SELECT report FROM reviews").fetchall()
    assert all(json.loads(r[0])["entity_status"] == "unverified" for r in reports)


def test_concurrent_claim_and_changed_identity(directory, monkeypatch):
    store, owner, _ = directory
    original = monitor.refresh

    def change(*a, **kw):
        assert run(store, owner)["status"] == "incomplete"
        monkeypatch.setattr(monitor, "resolve", lambda *a: None)
        return original(*a, **kw)

    monkeypatch.setattr(monitor, "refresh", change)
    assert run(store, owner)["status"] == "identity_changed"
    assert store.execute("SELECT report FROM reviews").fetchone() == (None,)


def test_failure_consumes_quota_and_never_retries(directory, monkeypatch):
    store, owner, _ = directory
    monkeypatch.setattr(monitor, "resolve", lambda o, d: (d, 1))
    calls = []

    def fail(domain, **kw):
        calls.append(domain)
        raise ValueError("sensitive")

    monkeypatch.setattr(monitor, "refresh", fail)

    def tick():
        return list(
            monitor.monitor(
                store,
                owner,
                ["example.com", "EXAMPLE.com", "example.org"],
                live=True,
                limit=1,
            )
        )

    assert [e["status"] for e in tick()] == ["failed", "deferred"]
    assert tick()[0]["cached"]
    assert calls == ["example.com", "example.org"]
    assert "sensitive" not in str(tick())
    assert run(store, owner)["cached"] is False
    with pytest.raises(ValueError):
        list(monitor.monitor(store, owner, ["example.com"]))


def test_cli_uses_persistent_claim(directory, monkeypatch, capsys, tmp_path):
    import sys

    _, owner, _ = directory
    fixture = Path(__file__).parents[1] / "examples" / "merchant-refresh.json"
    path = tmp_path / "reviews.sqlite"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "monitor",
            "--store",
            str(path),
            "--owner",
            owner,
            "--fixture",
            str(fixture),
            "example.com",
        ],
    )
    monitor.main()
    assert json.loads(capsys.readouterr().out)["new_leads"] == 2
    monitor.main()
    assert json.loads(capsys.readouterr().out)["cached"]
    assert path.stat().st_mode & 0o077 == 0
