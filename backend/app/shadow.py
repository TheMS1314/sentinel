"""Offline, bounded Shadow v1. No application startup, database or provider clients."""

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from app.core.private_artifacts import write_private_json
from app.core.rule_engine import ESCALATE, RuleEngine
from app.core.validation import identifier, validate_policy, validate_request
from app.models.policy import AgentPolicy, TransactionRequest

MAX_ROWS = 10000
MAX_BYTES = 8 * 1024 * 1024
POLICY_BYTES = 128 * 1024
HEADER = "schema,request_id,agent_id,occurred_at,merchant_id,merchant_name,category,amount_minor,currency,intent,prior_reserved_minor,prior_attempts,window_minutes,evidence,observed".split(
    ","
)
VERDICTS = ("APPROVE", "HOLD", "BLOCK", "UNKNOWN")


class Rejected(ValueError):
    """Messages must contain no user-provided text."""


def require(condition):
    if not condition:
        raise ValueError("invalid input")


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def policy(raw):
    """Require an explicit, complete AgentPolicy snapshot. Never fill defaults."""
    try:
        require(len(raw) <= POLICY_BYTES)
        data = json.loads(
            raw.decode("utf-8"), object_pairs_hook=unique, parse_float=Decimal
        )
        require(isinstance(data, dict))
        require(set(data) == set(AgentPolicy.__dataclass_fields__))
        require(type(data["active"]) is bool)
        require(type(data["version"]) is int and 1 <= data["version"] <= 2147483647)
        for key in ("max_amount_per_txn", "max_daily_total"):
            require(type(data[key]) in (int, Decimal))
            require(Decimal(data[key]).as_tuple().exponent >= -2)
        for key in ("allowed_categories", "blocked_merchants", "allowed_merchants"):
            require(
                isinstance(data[key], list)
                or (key == "allowed_merchants" and data[key] is None)
            )
        for key, keys in (
            ("time_window", {"start_hour", "end_hour"}),
            ("velocity", {"max_count", "window_minutes"}),
        ):
            require(isinstance(data[key], dict) and set(data[key]) == keys)
            require(all(type(x) is int for x in data[key].values()))
        p = AgentPolicy.from_dict(data)
        validate_policy(p)
        return p
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        ArithmeticError,
        RecursionError,
    ):
        raise Rejected("invalid policy snapshot") from None


def number(s):
    require(re.fullmatch(r"0|[1-9][0-9]{0,14}", s))
    return int(s)


def event(row, p):
    require(len(row) == len(HEADER))
    (
        v,
        ref,
        agent,
        stamp,
        merchant,
        name,
        category,
        amount,
        currency,
        intent,
        balance,
        attempts,
        window,
        evidence,
        actual,
    ) = row
    require(v == "1" and agent == p.agent_id and currency == "INR")
    require(evidence in ("CLEAR", "REVIEW", "UNKNOWN") and actual in VERDICTS)
    require(number(window) == p.velocity.window_minutes)
    require(
        re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
            stamp,
            re.ASCII,
        )
    )
    ts = datetime.fromisoformat(stamp).astimezone(timezone.utc)
    require(ts.year >= 1970)
    minor = number(amount)
    request = TransactionRequest(
        ref,
        agent,
        name,
        category,
        Decimal(minor) / 100,
        ts.hour,
        ts.isoformat(),
        intent,
        p.authorized_goal,
        merchant_id=identifier(merchant),
    )
    validate_request(request)
    return (
        ts,
        request,
        minor,
        number(balance) if balance else None,
        number(attempts) if attempts else None,
        evidence,
        actual,
    )


def decide(p, request, balance, attempts, evidence):
    if balance is None or attempts is None:
        return "UNKNOWN", "missing_history"
    result = RuleEngine().evaluate(
        p, request, [], reserved_total_paise=balance, attempt_count=attempts
    )
    if result.outcome == ESCALATE:
        return "HOLD", "semantic_review"
    if result.outcome != "APPROVE":
        return result.outcome, result.checked_rules[-1]
    if evidence == "UNKNOWN":
        return "UNKNOWN", "missing_evidence"
    if evidence == "REVIEW":
        return "HOLD", "evidence_review"
    return "APPROVE", "rules_passed"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def replay(raw, baseline, candidate, *, mode="observed", minutes=5):
    """Pure advisory comparison. Both policies see the same recorded attempts."""
    return _run(io.BytesIO(raw), baseline, candidate, mode, minutes)


def _run(stream, baseline, candidate, mode, minutes, emit=None):
    if (
        mode not in ("observed", "sequence")
        or type(minutes) is not int
        or not 1 <= minutes <= 120
    ):
        raise Rejected("invalid run settings or input size")
    a, b = policy(baseline), policy(candidate)
    if (a.owner_human_id, a.agent_id, a.velocity.window_minutes, a.authorized_goal) != (
        b.owner_human_id,
        b.agent_id,
        b.velocity.window_minutes,
        b.authorized_goal,
    ):
        raise Rejected("owner, agent, goal and velocity window must match")
    summaries = [Counter(), Counter()]
    amounts = [Counter(), Counter()]
    rows = []
    seen = set()
    last = None
    balances = [None, None]
    line = 1
    fingerprint = hashlib.sha256()
    size = 0
    try:
        while True:
            physical = stream.readline(16385)
            if not physical:
                break
            size += len(physical)
            require(
                size <= MAX_BYTES and len(physical) <= 16384 and b"\x00" not in physical
            )
            fingerprint.update(physical)
            record = next(csv.reader([physical.decode("utf-8")], strict=True))
            if line == 1:
                require(record == HEADER)
                line += 1
                continue
            require(line <= MAX_ROWS + 1)
            ts, req, minor, prior, attempts, evidence, actual = event(record, a)
            require(req.request_id not in seen and (last is None or ts >= last))
            seen.add(req.request_id)
            if mode == "observed" or last is None or ts.date() != last.date():
                balances = [prior, prior]
            last = ts
            pair = []
            for i, p in enumerate((a, b)):
                verdict, reason = decide(p, req, balances[i], attempts, evidence)
                pair.append({"verdict": verdict, "reason": reason})
                summaries[i][verdict] += 1
                amounts[i][verdict] += minor
                if verdict == "APPROVE":
                    balances[i] += minor
                elif verdict == "UNKNOWN":
                    balances[i] = None
            rows.append(
                {
                    "record": line,
                    "observed": actual,
                    "amount_minor": minor,
                    "baseline": pair[0],
                    "candidate": pair[1],
                    "changed": pair[0]["verdict"] != pair[1]["verdict"],
                }
            )
            if emit is not None:
                emit({"advisory_only": True, "provisional": True, **rows[-1]})
            line += 1
        require(rows)
    except (ValueError, OverflowError, csv.Error, ArithmeticError):
        raise Rejected(f"invalid or unordered replay data at record {line}") from None
    report = {
        "schema": "sentinel.shadow.v1",
        "engine": "deterministic_only",
        "observed_counts": {v: sum(r["observed"] == v for r in rows) for v in VERDICTS},
        "advisory_only": True,
        "mode": mode,
        "currency": "INR",
        "dataset_sha256": fingerprint.hexdigest(),
        "minutes_per_hold": minutes,
        "records": len(rows),
        "changed": sum(row["changed"] for row in rows),
        "rows": rows,
    }
    for i, (key, p, snapshot) in enumerate(
        (("baseline", a, baseline), ("candidate", b, candidate))
    ):
        report[key] = {
            "version": p.version,
            "sha256": digest(snapshot),
            "counts": {v: summaries[i][v] for v in VERDICTS},
            "amount_minor": {v: amounts[i][v] for v in VERDICTS},
            "estimated_review_minutes": summaries[i]["HOLD"] * minutes,
            "disagreements": sum(
                row["observed"] != "UNKNOWN"
                and row[key]["verdict"] not in ("UNKNOWN", row["observed"])
                for row in rows
            ),
        }
    return report


def bounded(path, limit):
    with path.open("rb") as source:
        return source.read(limit + 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("dataset", "baseline", "candidate", "output"):
        parser.add_argument(field, type=Path)
    parser.add_argument("--mode", choices=("observed", "sequence"), default="observed")
    parser.add_argument(
        "--mirror",
        action="store_true",
        help="read observed CSV from stdin (-) and emit provisional JSON lines",
    )
    parser.add_argument("--minutes", type=int, default=5)
    args = parser.parse_args()
    if any(
        value
        and key.startswith(
            (
                "RAZORPAY_",
                "SENTINEL_",
                "RECORDED_FUTURE_",
                "RISKRECON_",
                "REDIS_",
                "DATABASE_",
                "OPENROUTER_",
                "ANTHROPIC_",
                "OPENAI_",
                "PGPASSWORD",
                "AWS_",
            )
        )
        for key, value in os.environ.items()
    ):
        parser.exit(2, "shadow requires an isolated environment\n")
    try:
        if any(
            args.output.resolve() == path.resolve()
            for path in (args.dataset, args.baseline, args.candidate)
        ):
            raise Rejected("output overlaps input")
        baseline = bounded(args.baseline, POLICY_BYTES)
        candidate = bounded(args.candidate, POLICY_BYTES)
        if args.mirror:
            if args.dataset != Path("-") or args.mode != "observed":
                raise Rejected("mirror requires stdin and observed mode")
            report = _run(
                sys.stdin.buffer,
                baseline,
                candidate,
                args.mode,
                args.minutes,
                lambda obj: print(json.dumps(obj), flush=True),
            )
        else:
            with args.dataset.open("rb") as stream:
                report = _run(stream, baseline, candidate, args.mode, args.minutes)
        write_private_json(args.output, report)
    except Rejected as exc:
        parser.exit(2, f"{exc}\n")
    except (OSError, RuntimeError):
        parser.exit(2, "shadow file operation failed\n")
    print(
        json.dumps(
            {
                "complete": True,
                **{
                    k: report[k]
                    for k in (
                        "records",
                        "changed",
                        "mode",
                        "advisory_only",
                        "dataset_sha256",
                    )
                },
            }
        )
    )


if __name__ == "__main__":
    sys.exit(main())
