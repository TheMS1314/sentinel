"""Exercise SDK retries through FastAPI including a lost post-commit response."""

import json
from pathlib import Path
import sys
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from app.api.main import app
from app.core.orchestrator import SentinelOrchestrator
from app.models.db import Base, engine, SessionLocal, PaymentRecord, DecisionRecord

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sdk/python"))
from sentinel_sdk import APIError, Client, OutcomeUnknown, Purchase

ROOT = "https://sentinel.example/api"
ORDER = dict(
    request_id="order-1",
    agent_id="agent",
    merchant_id="shop",
    amount_paise=1001,
    stated_intent="buy weekly groceries",
)
RESULT = dict(
    request_id="order-1",
    verdict="HOLD",
    reasons=[],
    checked_rules=["velocity"],
    decided_by="rule_engine",
    policy_id="p",
    policy_version=1,
)


def client(handler, **options):
    return Client(
        ROOT, api_key="secret", transport=httpx.MockTransport(handler), **options
    )


def test_lost_response_and_conflict(monkeypatch):
    Base.metadata.create_all(engine)
    monkeypatch.setattr(SentinelOrchestrator, "dispatch_payment", lambda *args: None)
    uid = uuid.uuid4().hex
    key = "test-key-contracts"
    api = TestClient(app, headers={"X-API-Key": key})
    assert (
        api.post(
            "/policies",
            json=dict(
                agent_id=uid,
                owner_human_id=uid,
                time_window_start=0,
                time_window_end=23,
            ),
        ).status_code
        == 200
    )
    assert (
        api.post(
            "/merchants",
            json=dict(
                merchant_id=uid,
                owner_id=uid,
                legal_name="FreshMart",
                category="grocery",
                domain="fresh.example",
                operator_reference="test",
                expected_version=0,
            ),
        ).status_code
        == 200
    )
    calls = []

    def forward(req):
        assert req.headers["X-API-Key"] == key
        assert req.url.path == "/api/transactions/evaluate"
        calls.append(req.content)
        response = api.post("/transactions/evaluate", json=json.loads(req.content))
        if len(calls) == 1:
            assert response.status_code == 200
            raise httpx.ReadTimeout("lost after commit")
        return httpx.Response(response.status_code, content=response.content)

    order = Purchase(**(ORDER | dict(request_id=uid, agent_id=uid, merchant_id=uid)))
    with Client(ROOT, api_key=key, transport=httpx.MockTransport(forward)) as sdk:
        decision = sdk.evaluate(order)
        assert decision.verdict == "APPROVE"
        assert len(calls) == 2 and calls[0] == calls[1]
        with pytest.raises(APIError) as error:
            sdk.evaluate(order.model_copy(update={"amount_paise": 1200}))
        assert error.value.status_code == 409
        assert len(calls) == 3
    with SessionLocal() as db:
        assert db.query(DecisionRecord).filter_by(request_id=uid).count() == 1
        assert (
            db.query(PaymentRecord).filter_by(request_id=uid).one().amount_paise == 1001
        )


@pytest.mark.parametrize("amount", [False, 0, -1, 1.1, "1", 100_000_000_001])
def test_invalid_amount(amount):
    with pytest.raises(ValidationError):
        Purchase(**(ORDER | {"amount_paise": amount}))


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "https://key@host",
        "https://host/?key=a",
        "https://host/#test",
        "/api",
        "http://localhost.example",
    ],
)
def test_origin(url):
    with pytest.raises(ValueError):
        Client(url, api_key="secret")


@pytest.mark.parametrize("status", [301, 307, 400, 401, 403, 409, 422, 429])
def test_no_retry(status):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(
            status,
            headers={"Location": "https://elsewhere.example", "Retry-After": "60"},
            text="secret",
        )

    with client(handler) as sdk, pytest.raises(APIError) as error:
        sdk.evaluate(Purchase(**ORDER))
    assert len(calls) == 1 and error.value.status_code == status
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    "body",
    [
        {},
        RESULT | {"request_id": "other"},
        RESULT | {"verdict": "OK"},
        RESULT | {"policy_version": True},
        RESULT | {"reasons": "bad"},
    ],
)
def test_invalid_decision(body):
    with (
        client(lambda _: httpx.Response(200, json=body)) as sdk,
        pytest.raises(OutcomeUnknown),
    ):
        sdk.evaluate(Purchase(**ORDER))


@pytest.mark.parametrize("status", [408, 429, 502, 503, 504])
def test_backoff(status, monkeypatch):
    delays = []
    monkeypatch.setattr("sentinel_sdk.time.sleep", delays.append)

    def handler(req):
        assert json.loads(req.content)["amount"] == "10.01"
        if not delays:
            return httpx.Response(status, headers={"Retry-After": "2"})
        return httpx.Response(200, json=RESULT)

    with client(handler) as sdk:
        assert sdk.evaluate(Purchase(**ORDER)).verdict == "HOLD"
    assert len(delays) == 1 and 2 <= delays[0] < 3


def test_bounded_failure(monkeypatch):
    calls = []
    monkeypatch.setattr("sentinel_sdk.time.sleep", lambda _: None)

    def handler(req):
        calls.append(req.content)
        raise httpx.ReadTimeout("secret")

    with client(handler) as sdk, pytest.raises(OutcomeUnknown) as error:
        sdk.evaluate(Purchase(**ORDER))
    assert len(calls) == 3 and len(set(calls)) == 1
    assert error.value.__context__ is None


def test_unvalidated_copy_never_sent():
    order = Purchase(**ORDER).model_copy(update={"amount_paise": 1.7})
    with (
        client(lambda _: pytest.fail("unexpected request")) as sdk,
        pytest.raises(ValidationError),
    ):
        sdk.evaluate(order)


def test_timeout_then_denial_remains_uncertain(monkeypatch):
    monkeypatch.setattr("sentinel_sdk.time.sleep", lambda _: None)
    responses = iter([504, 403])
    with (
        client(lambda _: httpx.Response(next(responses))) as sdk,
        pytest.raises(OutcomeUnknown),
    ):
        sdk.evaluate(Purchase(**ORDER))


def test_block_and_smallest_amount():
    def handler(req):
        assert json.loads(req.content)["amount"] == "0.01"
        return httpx.Response(200, json=RESULT | {"verdict": "BLOCK"})

    with client(handler) as sdk:
        assert (
            sdk.evaluate(Purchase(**(ORDER | {"amount_paise": 1}))).verdict == "BLOCK"
        )


def test_invalid_content_encoding_is_an_unknown_outcome():
    def handler(req):
        raise httpx.DecodingError("unreadable response", request=req)

    with client(handler, retries=0) as sdk, pytest.raises(OutcomeUnknown):
        sdk.evaluate(Purchase(**ORDER))
