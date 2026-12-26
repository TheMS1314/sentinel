"""Independent advisory review of a recorded assessment. No payment authority."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.risk_score import FLAG_THRESHOLD
from app.models.db import (
    DecisionRecord,
    IntelligenceAssessment,
    PolicyRecord,
    SessionLocal,
    TransactionRecord,
)

INPUT_BOUND = 2048
OUTPUT_BOUND = 256
PROMPT = (
    "Review fraud risk for a recorded purchase. Scores are 0-100, higher is riskier. "
    "Signals are historical heuristics. Missing, stale or ambiguous evidence warrants REVIEW. "
    "Return exactly one word LOW, REVIEW or HIGH. Never authorize a transaction.\n"
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Signals(Strict):
    behavioral_score: float | None = Field(ge=0, le=100)
    cyber_score: int | None = Field(ge=0, le=100)
    threat: Literal["matched", "stale", "no_local_match", "not_assessed"]
    correlated: bool | None
    provider_hold: bool
    operator_identity: bool
    locally_restricted: bool = Field(exclude=True)


def signals_for(owner, request_id):
    # Both the recorded policy and the transaction must reference the same agent.
    with SessionLocal() as db:
        row = db.execute(
            select(
                DecisionRecord.risk_score,
                IntelligenceAssessment.report,
                DecisionRecord.verdict,
            )
            .select_from(DecisionRecord)
            .join(
                TransactionRecord,
                TransactionRecord.request_id == DecisionRecord.request_id,
            )
            .join(PolicyRecord, PolicyRecord.policy_id == DecisionRecord.policy_id)
            .join(
                IntelligenceAssessment,
                IntelligenceAssessment.request_id == DecisionRecord.request_id,
            )
            .where(
                DecisionRecord.request_id == request_id,
                PolicyRecord.owner_human_id == owner,
                PolicyRecord.agent_id == TransactionRecord.agent_id,
            )
        ).one_or_none()
    if row is None:
        raise ValueError("No scoped assessment")
    score, report, verdict = row
    vendor, relations = report["vendor"], report["relations"]
    return Signals(
        locally_restricted=verdict != "APPROVE" or report["recommendation"] != "PASS",
        behavioral_score=score,
        cyber_score=vendor["score"] if vendor["status"] == "current" else None,
        threat=report["threat"]["status"],
        correlated=relations["alert"]
        if relations["enabled"] and not relations["truncated"]
        else None,
        provider_hold=any(item["hold"] for item in report["provider_evidence"]),
        operator_identity=report["coverage"] == "registered_operator_identity",
    )


class Model(Strict):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
    # USD per million tokens equals microdollars per token. Round rates up.
    input_rate: int = Field(gt=0, le=100000)
    output_rate: int = Field(gt=0, le=100000)

    def reservation(self):
        return INPUT_BOUND * self.input_rate + OUTPUT_BOUND * self.output_rate


class Plan(Strict):
    openai: Model
    anthropic: Model
    per_review_microusd: int = Field(gt=0, le=10**10)
    monthly_microusd: int = Field(gt=0, le=10**12)


def reserve(db, request_id, owner, plan):
    amount = plan.openai.reservation() + plan.anthropic.reservation()
    if plan.openai.name.casefold() == plan.anthropic.name.casefold():
        raise ValueError("Distinct models required")
    db.execute("""CREATE TABLE IF NOT EXISTS dual_reviews (
      request_id TEXT PRIMARY KEY, owner TEXT NOT NULL, month TEXT NOT NULL,
      reserved INTEGER NOT NULL, plan TEXT NOT NULL, result TEXT)""")
    # Commit before either POST. Crashes and ambiguous failures keep both charges.
    with db:
        db.execute("BEGIN IMMEDIATE")
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        spent = db.execute(
            "SELECT coalesce(sum(reserved),0) FROM dual_reviews WHERE month=?", (month,)
        ).fetchone()[0]
        if amount > plan.per_review_microusd or spent + amount > plan.monthly_microusd:
            raise ValueError("Budget exhausted")
        db.execute(
            "INSERT INTO dual_reviews VALUES (?,?,?,?,?,NULL)",
            (request_id, owner, month, amount, plan.model_dump_json()),
        )
    return amount


def query(client, provider, model, key, prompt):
    messages = [{"role": "user", "content": prompt}]
    if provider == "openai":
        url = "https://api.openai.com/v1/chat/completions"
        headers = {"Authorization": f"Bearer {key}"}
        body = dict(
            model=model.name, messages=messages, max_completion_tokens=OUTPUT_BOUND
        )
    else:
        url = "https://api.anthropic.com/v1/messages"
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        body = dict(model=model.name, messages=messages, max_tokens=OUTPUT_BOUND)
    headers["Accept-Encoding"] = "identity"
    with client.stream(
        "POST", url, headers=headers, json=body, follow_redirects=False
    ) as response:
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity") != "identity":
            raise ValueError("Unexpected response encoding")
        raw = bytearray()
        for part in response.iter_bytes():
            if len(raw) + len(part) > 65536:
                raise ValueError("Oversized response")
            raw.extend(part)
    data = json.loads(raw)
    usage = data["usage"]
    if provider == "openai":
        (choice,) = data["choices"]
        if (
            choice["finish_reason"] != "stop"
            or not isinstance(choice["message"], dict)
            or choice["message"].get("refusal")
            or choice["message"].get("tool_calls")
        ):
            raise ValueError("Incomplete response")
        vote = choice["message"]["content"]
        inputs, outputs = usage["prompt_tokens"], usage["completion_tokens"]
    else:
        (block,) = data["content"]
        if data["stop_reason"] != "end_turn" or block["type"] != "text":
            raise ValueError("Incomplete response")
        vote = block["text"]
        inputs, outputs = usage["input_tokens"], usage["output_tokens"]
    if (
        not isinstance(vote, str)
        or vote.strip() not in ("LOW", "REVIEW", "HIGH")
        or type(inputs) is not int
        or not 0 < inputs <= INPUT_BOUND
        or type(outputs) is not int
        or not 0 < outputs <= OUTPUT_BOUND
    ):
        raise ValueError("Invalid response")
    return dict(vote=vote.strip(), input_tokens=inputs, output_tokens=outputs)


def verify(db, owner, request_id, signals, plan, *, transport=None):
    prompt = PROMPT + signals.model_dump_json()
    keys = {
        p: os.getenv("SENTINEL_REVIEW_" + p.upper() + "_KEY", "").strip()
        for p in ("openai", "anthropic")
    }
    if not all(k and k.isascii() and k.isprintable() for k in keys.values()):
        raise ValueError("Missing credentials")
    if any(m.name.startswith("replace-") for m in (plan.openai, plan.anthropic)):
        raise ValueError("Replace example models before review")
    reserved = reserve(db, request_id, owner, plan)
    votes = {}
    for provider, key in keys.items():
        try:
            # Independent clients and identical evidence. Neither sees the other vote.
            with httpx.Client(
                timeout=20, trust_env=False, transport=transport
            ) as client:
                votes[provider] = query(
                    client, provider, getattr(plan, provider), key, prompt
                )
        except (
            httpx.HTTPError,
            ValueError,
            KeyError,
            TypeError,
            RecursionError,
            OSError,
        ):
            votes[provider] = {"vote": "UNAVAILABLE"}
    labels = {v["vote"] for v in votes.values()}
    status = "manual_review"
    if labels == {"HIGH"}:
        status = "high_risk_consensus"
    elif (
        labels == {"LOW"}
        and not signals.locally_restricted
        and signals.operator_identity
        and not signals.provider_hold
        and signals.threat == "no_local_match"
        and signals.correlated is False
        and signals.cyber_score is not None
        and signals.cyber_score < 70
        and signals.behavioral_score is not None
        and signals.behavioral_score < FLAG_THRESHOLD
    ):
        status = "low_risk_consensus"
    result = dict(
        advisory_only=True, status=status, votes=votes, reserved_microusd=reserved
    )
    with db:
        db.execute(
            "UPDATE dual_reviews SET result=? WHERE request_id=? AND owner=?",
            (json.dumps(result), request_id, owner),
        )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument(
        "--live",
        action="store_true",
        required=True,
        help="Authorize two potentially billable model calls",
    )
    args = parser.parse_args()
    old = os.umask(0o077)
    try:
        if str(args.store) == ":memory:":
            raise ValueError("Persistent ledger required")
        plan = Plan.model_validate_json(args.plan.read_bytes())
        signals = signals_for(args.owner, args.request_id)
        with closing(sqlite3.connect(args.store, timeout=10)) as db:
            result = verify(db, args.owner, args.request_id, signals, plan)
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        sqlite3.Error,
        SQLAlchemyError,
        RecursionError,
    ):
        parser.exit(
            1,
            "Review unavailable. Check scope, plan, keys and existing reservations. Manual review required.\n",
        )
    finally:
        os.umask(old)
    print(json.dumps(result, indent=2))
    if any(v["vote"] == "UNAVAILABLE" for v in result["votes"].values()):
        parser.exit(1, "Incomplete pair. Keep reservation and review manually.\n")


if __name__ == "__main__":
    main()
