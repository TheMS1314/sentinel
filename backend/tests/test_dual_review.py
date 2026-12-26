from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
from threading import Barrier

import httpx
import pytest

from app.ops import dual_review as review
from test_budgets import evaluator, estate as estate, plan as shared_plan
from test_intelligence import request


@pytest.fixture
def config(monkeypatch):
    for p in ("OPENAI", "ANTHROPIC"):
        monkeypatch.setenv("SENTINEL_REVIEW_" + p + "_KEY", p + "-secret")
    return review.Plan(
        openai=review.Model(name="gpt-test", input_rate=5, output_rate=20),
        anthropic=review.Model(name="claude-test", input_rate=10, output_rate=40),
        per_review_microusd=46080,
        monthly_microusd=46080,
    )


@pytest.fixture
def ledger():
    with closing(sqlite3.connect(":memory:")) as db:
        yield db


def signals(**overrides):
    return review.Signals(
        **(
            dict(
                behavioral_score=12.5,
                cyber_score=25,
                threat="no_local_match",
                correlated=False,
                provider_hold=False,
                operator_identity=True,
                locally_restricted=False,
            )
            | overrides
        )
    )


def test_scope_and_minimization(estate):
    db, _, _, policies = estate
    shared_plan(estate)
    p = policies[0]
    tx = request(p)
    evaluator(db).evaluate_transaction(p, tx)
    data = review.signals_for(p.owner_human_id, tx.request_id).model_dump_json()
    for value in (
        p.owner_human_id,
        tx.request_id,
        tx.merchant_name,
        tx.stated_intent,
        "locally_restricted",
    ):
        assert value not in data
    with pytest.raises(ValueError):
        review.signals_for("different-owner", tx.request_id)


def respond(request, vote):
    if request.url.host == "api.openai.com":
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": vote}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 4},
            },
        )
    return httpx.Response(
        200,
        json={
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": vote}],
            "usage": {"input_tokens": 120, "output_tokens": 6},
        },
    )


@pytest.mark.parametrize(
    "first,second,status",
    [
        ("LOW", "LOW", "low_risk_consensus"),
        ("HIGH", "HIGH", "high_risk_consensus"),
        ("HIGH", "LOW", "manual_review"),
        ("REVIEW", "REVIEW", "manual_review"),
        ("unexpected free text", "LOW", "manual_review"),
        (None, "HIGH", "manual_review"),
    ],
)
def test_independent_votes(ledger, config, first, second, status):
    sent = []

    def handle(req):
        body = json.loads(req.content)
        sent.append(body["messages"])
        assert ledger.execute("select reserved from dual_reviews").fetchone() == (
            46080,
        )
        assert not ledger.in_transaction
        if len(sent) == 1:
            assert req.url.host == "api.openai.com"
            assert req.headers["authorization"] == "Bearer OPENAI-secret"
            assert "x-api-key" not in req.headers
            assert body["max_completion_tokens"] == 256
            if first is None:
                return httpx.Response(429, text="private")
            return respond(req, first)
        assert req.url.host == "api.anthropic.com"
        assert req.headers["x-api-key"] == "ANTHROPIC-secret"
        assert "authorization" not in req.headers
        assert body["max_tokens"] == 256
        return respond(req, second)

    result = review.verify(
        ledger, "owner", "id", signals(), config, transport=httpx.MockTransport(handle)
    )
    assert len(sent) == 2 and sent[0] == sent[1]
    assert result["status"] == status and result["advisory_only"]
    assert not any(x in str(result) for x in ["private", "unexpected", "secret"])
    with pytest.raises(ValueError):
        review.verify(
            ledger,
            "owner",
            "another",
            signals(),
            config,
            transport=httpx.MockTransport(handle),
        )
    assert len(sent) == 2


@pytest.mark.parametrize(
    "override",
    [
        dict(threat="matched"),
        dict(provider_hold=True),
        dict(correlated=None),
        dict(behavioral_score=50),
        dict(cyber_score=80),
        dict(locally_restricted=True),
        dict(operator_identity=False),
    ],
)
def test_consensus_cannot_clear_local_controls(ledger, config, override):
    transport = httpx.MockTransport(lambda req: respond(req, "LOW"))
    result = review.verify(
        ledger, "owner", "id", signals(**override), config, transport=transport
    )
    assert result["status"] == "manual_review"


def test_no_calls_on_invalid_config(ledger, config, monkeypatch):
    def verify(c):
        with pytest.raises(ValueError):
            review.verify(
                ledger,
                "owner",
                "id",
                signals(),
                c,
                transport=httpx.MockTransport(lambda _: pytest.fail("network")),
            )

    verify(config.model_copy(update={"per_review_microusd": 46079}))
    verify(config.model_copy(update={"anthropic": config.openai}))
    monkeypatch.delenv("SENTINEL_REVIEW_OPENAI_KEY")
    verify(config)
    with pytest.raises(ValueError):
        review.Model(name="a", input_rate=0, output_rate=1)


def test_duplicate_request_is_never_rebilled(ledger, config):
    config.monthly_microusd *= 2
    review.reserve(ledger, "id", "operator", config)
    with pytest.raises(sqlite3.IntegrityError):
        review.reserve(ledger, "id", "operator", config)
    assert ledger.execute("select count(*) from dual_reviews").fetchone() == (1,)


def test_concurrent_budget(tmp_path, config):
    path = tmp_path / "budget.db"
    gate = Barrier(4)

    def attempt(i):
        with closing(sqlite3.connect(path)) as db:
            gate.wait()
            try:
                return review.reserve(db, str(i), "owner", config)
            except ValueError:
                return 0

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(attempt, range(4))) == 46080


@pytest.mark.parametrize(
    "bad", ["redirect", "truncated", "oversize", "usage", "invalid_json", "timeout"]
)
def test_provider_errors_do_not_leak_or_retry(ledger, config, bad):
    calls = []

    def handle(req):
        calls.append(req.url.host)
        if len(calls) == 2:
            return respond(req, "LOW")
        if bad == "redirect":
            return httpx.Response(
                302, headers={"Location": "https://example.com/private"}
            )
        if bad == "timeout":
            raise httpx.ReadTimeout("private")
        if bad == "oversize":
            return httpx.Response(200, content=b"x" * 65537)
        if bad == "invalid_json":
            return httpx.Response(200, content=b"private")
        data = respond(req, "LOW").json()
        if bad == "truncated":
            data["choices"][0]["finish_reason"] = "length"
        else:
            data["usage"]["prompt_tokens"] = 2049
        return httpx.Response(200, json=data)

    report = review.verify(
        ledger, "owner", "id", signals(), config, transport=httpx.MockTransport(handle)
    )
    assert calls == ["api.openai.com", "api.anthropic.com"]
    assert report["status"] == "manual_review"
    assert report["votes"]["openai"] == {"vote": "UNAVAILABLE"}
    assert (
        "private" not in ledger.execute("select result from dual_reviews").fetchone()[0]
    )


def test_cli_needs_explicit_consent(monkeypatch, tmp_path):
    import sys

    path = tmp_path / "store"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "review",
            "--store",
            str(path),
            "--request-id",
            "r",
            "--owner",
            "o",
            "--plan",
            "missing",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        review.main()
    assert exc.value.code == 2
    assert not path.exists()


def test_new_month_resets_limit_but_not_request_history(ledger, config, monkeypatch):
    from datetime import datetime

    class Clock(datetime):
        month_number = 1

        @classmethod
        def now(cls, tz):
            return datetime(2026, cls.month_number, 1, tzinfo=tz)

    monkeypatch.setattr(review, "datetime", Clock)
    review.reserve(ledger, "first", "owner", config)
    with pytest.raises(ValueError):
        review.reserve(ledger, "second", "other", config)
    Clock.month_number = 2
    with pytest.raises(sqlite3.IntegrityError):
        review.reserve(ledger, "first", "owner", config)
    review.reserve(ledger, "second", "other", config)
    assert ledger.execute("select count(*) from dual_reviews").fetchone() == (2,)
