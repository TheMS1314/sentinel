"""Exercise the transactional outbox without sending real webhooks."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
import hmac
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from app.api.main import app
from app.core import approval_events as events
from app.core.intelligence import processing_time, utc
from app.core.operations import claim_delivery, finish_delivery
from app.models.db import (
    ApprovalDelivery as Delivery,
    SessionLocal,
    PaymentRecord,
    DecisionRecord,
)
from test_approvals import publish, submit, vote
from test_budgets import estate as estate, evaluator
from test_intelligence import request

SECRET = "synthetic-" + "s" * 32
ADMIN = {"X-API-Key": "test-key-contracts"}
ROOT = "/ops/approval-events"


@pytest.fixture
def enabled(estate, monkeypatch):
    db = estate[0]
    monkeypatch.setenv("SENTINEL_APPROVAL_ALLOWED_HOSTS", "sink.example")
    monkeypatch.setenv("SENTINEL_APPROVAL_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("SENTINEL_APPROVAL_WEBHOOK_URL", "https://sink.example/hook")
    monkeypatch.delenv("SENTINEL_APPROVAL_SLACK_URL", raising=False)
    db.query(Delivery).delete()
    publish(estate)
    yield estate
    db.rollback()
    db.query(Delivery).delete()
    db.commit()


@pytest.mark.parametrize(
    "url",
    [
        "http://sink.example",
        "https://untrusted.example",
        "https://user@sink.example",
        "https://sink.example/#fragment",
        "https://other.example\\@sink.example",
    ],
)
def test_invalid_target(enabled, monkeypatch, url):
    monkeypatch.setenv("SENTINEL_APPROVAL_WEBHOOK_URL", url)
    with pytest.raises(ValueError):
        events.targets()


def test_rollback_replay_and_resolution(enabled, monkeypatch):
    db, _, teams, policies = enabled
    p = policies[0]
    order = request(p, amount=200)
    worker = evaluator(db)
    original = events.enqueue

    def crash(*args):
        original(*args)
        db.flush()
        raise RuntimeError("rollback")

    with monkeypatch.context() as ctx:
        ctx.setattr(events, "enqueue", crash)
        with pytest.raises(RuntimeError, match="rollback"):
            worker.evaluate_transaction(p, order, actor_id="maker")
    assert not db.query(Delivery).count()
    assert not db.query(DecisionRecord).filter_by(request_id=order.request_id).count()
    for _ in range(2):
        assert worker.evaluate_transaction(p, order, actor_id="maker").verdict == "HOLD"
    assert db.query(Delivery).count() == 3
    vote(db, order.request_id, teams[0])
    assert not db.get(PaymentRecord, order.request_id)
    vote(db, order.request_id, teams[0], "owner", "bob")
    assert db.query(Delivery).filter_by(state="cancelled").count() == 2
    assert {r.kind for r in db.query(Delivery).filter_by(state="pending")} == {
        "approval.requested",
        "approval.first_vote",
        "approval.approved",
    }


def test_signature_redaction_slack_and_due_time(enabled, monkeypatch):
    db = enabled[0]
    monkeypatch.setenv(
        "SENTINEL_APPROVAL_SLACK_URL", "https://sink.example/slack-token"
    )
    rid = submit(enabled).request_id
    with patch("requests.Session.post") as post:
        post.return_value.__enter__.return_value.status_code = 204
        for dest, config in events.targets().items():
            assert events.deliver(db, dest, config)
            args = post.call_args.kwargs
            raw = args["data"]
            assert (
                args["headers"]["X-Sentinel-Signature"]
                == hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
            )
            assert not args["allow_redirects"] and args["verify"] is True
            assert (
                rid.encode() in raw and b"maker" not in raw and b"groceries" not in raw
            )
            if config[2] == "SLACK":
                assert set(json.loads(raw)) == {"text"}
            else:
                assert (
                    json.loads(raw)["event_id"]
                    == args["headers"]["X-Sentinel-Event-Id"]
                )
            assert not events.deliver(db, dest, config)
            row = (
                db.query(Delivery)
                .filter_by(destination=dest, kind="approval.escalated")
                .one()
            )
            row.next_attempt_at = processing_time(db) - timedelta(seconds=1)
            db.commit()
            assert events.deliver(db, dest, config)
            assert b"approval.escalated" in post.call_args.kwargs["data"]
    assert db.query(Delivery).filter_by(state="delivered").count() == 4


def test_timeout_and_dead_letter_retry(enabled, monkeypatch):
    db = enabled[0]
    rid = submit(enabled).request_id
    dest, config = next(iter(events.targets().items()))
    event = db.query(Delivery).filter_by(kind="approval.requested").one()
    event_id = event.event_id
    client = TestClient(app)
    url = ROOT + "/" + event_id
    with patch("requests.Session.post") as post:
        post.return_value.__enter__.return_value.status_code = 503
        for n in range(1, 6):
            assert events.deliver(db, dest, config)
            db.refresh(event)
            assert event.attempts == n
            if n < 5:
                assert utc(event.next_attempt_at) > processing_time(db)
                event.next_attempt_at = processing_time(db) - timedelta(seconds=1)
                db.commit()
        assert event.state == "failed"
        assert not events.deliver(db, dest, config)
        assert client.get(ROOT).status_code in (401, 403)
        assert (
            client.get(
                ROOT, params={"request_id": rid, "state": "failed"}, headers=ADMIN
            ).json()["counts"]["failed"]
            == 1
        )
        retry = dict(headers=ADMIN, json={"reason": "Receiver restored"})
        with monkeypatch.context() as ctx:
            ctx.setenv(
                "SENTINEL_APPROVAL_WEBHOOK_URL", "https://sink.example/replacement"
            )
            assert client.post(url + "/retry", **retry).status_code == 409
        assert client.post(url + "/retry", **retry).status_code == 200
        assert client.post(url + "/retry", **retry).status_code == 409
        post.return_value.__enter__.return_value.status_code = 202
        assert events.deliver(db, dest, config)
        assert len({call.kwargs["data"] for call in post.call_args_list}) == 1
    detail = client.get(url, headers=ADMIN)
    assert detail.json()["state"] == "delivered"
    assert len(detail.json()["history"]) == 7
    assert "sink.example" not in detail.text and SECRET not in detail.text


def test_replica_claim_and_stale_completion(enabled):
    db = enabled[0]
    submit(enabled)
    dest = next(iter(events.targets()))

    def claim(_):
        with SessionLocal() as session:
            return claim_delivery(session, Delivery, destination=dest)

    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = [x for x in pool.map(claim, range(4)) if x]
    assert len(claims) == 1
    eid, token, _, _ = claims[0]
    db.get(Delivery, eid).lease_expires_at = processing_time(db) - timedelta(seconds=1)
    db.commit()
    _, new, _, attempt = claim(None)
    assert not finish_delivery(db, Delivery, eid, token, 1, None)
    assert finish_delivery(db, Delivery, eid, new, attempt, None)
    db.commit()
    assert db.get(Delivery, eid).state == "delivered"


def test_offline_default_creates_no_outbound_work(estate):
    publish(estate)
    rid = submit(estate).request_id
    assert events.targets() == {}
    assert estate[0].query(Delivery).filter_by(request_id=rid).count() == 0


def test_network_timeout_is_sanitized_and_expiry_can_be_delivered(enabled):
    import requests

    db = enabled[0]
    submit(enabled)
    dest, config = next(iter(events.targets().items()))
    with patch("requests.Session.post", side_effect=requests.Timeout("private-url")):
        assert events.deliver(db, dest, config)
    row = db.query(Delivery).filter_by(kind="approval.requested").one()
    assert row.last_error == "Timeout"
    expiry = db.query(Delivery).filter_by(kind="approval.expired").one()
    expiry.next_attempt_at = processing_time(db) - timedelta(seconds=1)
    db.commit()
    with patch("requests.Session.post") as post:
        post.return_value.__enter__.return_value.status_code = 200
        assert events.deliver(db, dest, config)
        assert json.loads(post.call_args.kwargs["data"])["type"] == "approval.expired"
    db.refresh(expiry)
    assert expiry.state == "delivered"
