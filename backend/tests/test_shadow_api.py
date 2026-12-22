import base64
import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, func

from app.api import shadow
from app.api.main import app
from app.models.db import (
    Base,
    SessionLocal,
    engine,
    PolicyRecord,
    TransactionRecord,
    PaymentRecord,
    DecisionRecord,
    EvaluationJob,
)

SAMPLE = Path(__file__).resolve().parents[1] / "examples/shadow"
CSV = (SAMPLE / "events.csv").read_bytes()
KEYS = {
    name: name.ljust(36, "-")
    for name in ["admin", "owner", "foreign", "reviewer", "agent"]
}
URL = "/shadow/replay"


def payload(data=CSV, **overrides):
    return dict(
        {
            "dataset": base64.b64encode(data).decode(),
            "policy_id": "data-policy",
            "agent_id": "research01",
            "version": 1,
            "transaction_minor": 30000,
            "daily_minor": 70000,
        },
        **overrides,
    )


@pytest.fixture
def client(monkeypatch):
    Base.metadata.create_all(engine)
    monkeypatch.setenv(
        "SENTINEL_CREDENTIALS",
        json.dumps(
            [
                dict(
                    key=key,
                    subject=name,
                    role="owner" if name == "foreign" else name,
                    agent_ids=["research01"],
                    owner_id="other" if name == "foreign" else "finance01",
                )
                for name, key in KEYS.items()
            ]
        ),
    )
    policy = json.loads((SAMPLE / "baseline.json").read_bytes())
    with SessionLocal() as db:
        db.add(
            PolicyRecord(
                policy_id=policy["policy_id"],
                agent_id=policy["agent_id"],
                owner_human_id="finance01",
                version=1,
                active=True,
                policy_json=policy,
            )
        )
        db.commit()
    try:
        yield TestClient(app)
    finally:
        with SessionLocal() as db:
            db.query(PolicyRecord).filter_by(policy_id="data-policy").delete()
            db.commit()


def post(client, role="owner", body=None):
    return client.post(URL, json=body or payload(), headers={"X-API-Key": KEYS[role]})


def state():
    with SessionLocal() as db:
        return [
            db.scalar(select(func.count()).select_from(t))
            for t in (
                PolicyRecord,
                TransactionRecord,
                DecisionRecord,
                PaymentRecord,
                EvaluationJob,
            )
        ] + [
            db.query(PolicyRecord).filter_by(policy_id="data-policy").one().policy_json
        ]


@pytest.mark.parametrize(
    "role,mode,count", [("admin", "observed", 1), ("owner", "sequence", 2)]
)
def test_scoped_replay(client, role, mode, count, monkeypatch):
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "must-never-leak")
    before = state()
    response = post(client, role, payload(mode=mode))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    report = response.json()
    assert report["changed"] == count and report["advisory_only"]
    assert report["baseline"]["transaction_minor"] == 50000
    assert report["candidate"]["transaction_minor"] == 30000
    assert report["candidate"]["hypothetical"]
    assert all(
        value not in response.text
        for value in ["finance01", "Vendor A", "buy data credits", "must-never-leak"]
    )
    assert state() == before


@pytest.mark.parametrize("role", ["foreign", "agent", "reviewer"])
def test_scope(client, role):
    assert post(client, role).status_code == 403


def test_authentication(client):
    assert client.post(URL, json=payload()).status_code == 401


@pytest.mark.parametrize(
    "body,status",
    [
        (payload(version=2), 409),
        (payload(policy_id="other"), 409),
        (payload(transaction_minor=True), 422),
        (payload(daily_minor=0), 422),
        (payload(transaction_minor=1.5), 422),
        (payload(minutes=121), 422),
        (payload(mode="execute"), 422),
        (payload(extra=1), 422),
        (payload(dataset="!!!!"), 422),
        (payload(b"private data"), 422),
        (payload(CSV.replace(b"research01", b"private data")), 422),
        (payload(b"a\n" * 2002), 413),
        (payload(b"a" * (shadow.MAX_BYTES + 1)), 422),
    ],
)
def test_reject_invalid(client, body, status):
    result = post(client, body=body)
    assert result.status_code == status
    assert "private data" not in result.text


def test_no_secrets_timeout_releases_slots(monkeypatch, client):
    def timeout(args, **kwargs):
        assert (
            kwargs["env"] == {}
            and kwargs["close_fds"]
            and "-I" in args
            and "-S" in args
        )
        raise subprocess.TimeoutExpired(args, 6)

    with monkeypatch.context() as m:
        m.setattr(shadow.subprocess, "run", timeout)
        for _ in range(3):
            assert post(client).status_code == 503
    assert post(client).status_code == 200


def test_backpressure(client):
    with shadow.SLOTS, shadow.SLOTS:
        response = post(client)
        assert response.status_code == 503 and response.headers["retry-after"] == "3"
