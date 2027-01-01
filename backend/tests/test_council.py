import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError

from app.agents.council import Case, ollama, review, run


@pytest.fixture
def case():
    return Case(
        question="What next?",
        options={"a": "Compare", "b": "Trace"},
        reviewers={"db": "Database", "ops": "Operations", "qa": "Quality"},
        evidence={"log": "Counts", "timing": "Measured delay"},
    )


def answer(p):
    if p["stage"] == "questions":
        return {"questions": {role: f"Why {role}?" for role in p["case"]["reviewers"]}}
    return dict(
        choice="a" if p["stage"] == "initial" else "b",
        evidence=["log", "timing"],
        reason="Measured stalls",
        falsifier="Normal waits",
    )


def test_parallel_blind_then_challenge_and_replay(case):
    seen = set()
    ready = asyncio.Event()

    async def ask(p):
        if p["stage"] == "independent":
            assert p["context"] == {}
            seen.add(p["role"])
            if seen == case.reviewers.keys():
                ready.set()
            await ready.wait()
        if p["stage"] == "challenge":
            assert p["task"] == f"Why {p['role']}?"
            assert "challenge" not in p["context"]
            assert len(p["context"]["independent"]) == 3
        vote = answer(p)
        if p["stage"] == "challenge" and p["role"] == "qa":
            vote["choice"] = "a"
        return vote

    report = asyncio.run(review(case, ask, timeout=1))
    assert report["decision"]["counts"] == {"a": 1, "b": 3}
    assert report["decision"]["choice"] == "b"
    report["decision"]["choice"] = "a"
    assert asyncio.run(run(case, None, report))["decision"]["choice"] == "b"
    case.question = "Changed"
    with pytest.raises(ValueError):
        asyncio.run(run(case, None, report))


@pytest.mark.parametrize(
    "problem",
    [
        "split",
        "timeout",
        "unknown",
        "invalid",
        "abstain",
        "questions",
        "chair",
        "one_source",
        "unblinded",
    ],
)
def test_escalation(case, problem):
    async def ask(p):
        stage, role = p["stage"], p["role"]
        v = answer(p)
        if problem == "questions" and stage == "questions":
            return {"questions": {"qa": "Why?"}}
        if problem == "unblinded" and role != "qa":
            if stage == "independent":
                return None
            assert stage != "challenge"
        if problem == "one_source" and stage != "questions":
            v["evidence"] = ["log", "log"]
        if problem == "chair" and stage == "final":
            v["choice"] = "a"
        if stage == "challenge" and role != "qa":
            if problem == "timeout":
                await asyncio.sleep(1)
            if problem == "unknown":
                v["evidence"] = ["invented"]
            if problem == "invalid":
                v["extra"] = "spoof"
            if problem == "split":
                v["choice"] = "a"
            if problem == "abstain":
                v["choice"] = "abstain"
        return v

    result = asyncio.run(review(case, ask, timeout=0.05))
    assert result["decision"]["status"] == "escalate"
    assert result["decision"]["choice"] is None


def test_http_adapter(case):
    calls = []

    def handler(req):
        assert req.url.host == "127.0.0.1"
        body = json.loads(req.content)
        p = json.loads(body["messages"][1]["content"])
        calls.append(p["stage"])
        return httpx.Response(200, json={"message": {"content": json.dumps(answer(p))}})

    async def execute():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await review(case, ollama(client, "example"))

    assert asyncio.run(execute())["decision"]["status"] == "recommend"
    assert len(calls) == 9


def test_reject_duplicate_roles(case):
    data = case.model_dump()
    data["reviewers"]["ops"] = "database"
    with pytest.raises(ValidationError):
        Case.model_validate(data)
