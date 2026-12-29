"""Blind review protocol, including the original owner and policy boundary."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.eval.blind_review import ABSTAIN, compare, prepare, score
from app.eval.feedback_curation import canonical_hash
from app.eval.review_cli import main
from app.eval.review_sample import sample
from app.models.db import (
    Base,
    DecisionRecord,
    PolicyRecord,
    SessionLocal,
    TransactionRecord,
    engine,
)
from app.models.policy import AgentPolicy

NOW = datetime.now(timezone.utc) - timedelta(days=1)
START, END = NOW - timedelta(hours=2), NOW + timedelta(hours=2)


def add_case(db, owner, verdict, *, at=NOW, tag="", amount=123.45):
    token = uuid4().hex
    policy = AgentPolicy("p_" + token, "a_" + token, owner)
    db.add(
        PolicyRecord(
            policy_id=policy.policy_id,
            agent_id=policy.agent_id,
            owner_human_id=owner,
            version=1,
            active=False,
            policy_json=policy.to_dict(),
        )
    )
    tx = TransactionRecord(
        request_id="req_" + token,
        agent_id=policy.agent_id,
        amount=amount,
        merchant_name="Corner Market",
        merchant_category="grocery",
        raw_agent_goal="PRIVATE-GOAL",
        stated_intent="weekly groceries",
        requested_at_hour=at.hour,
        requested_at_iso=at.isoformat(),
        scenario_tag=tag,
        submitted_by="sender",
        created_at=at,
    )
    tx.decision = DecisionRecord(
        verdict=verdict,
        reasons=["PRIVATE-REASON"],
        checked_rules=["PRIVATE-RULE"],
        policy_id=policy.policy_id,
        policy_version=1,
        policy_snapshot=policy.to_dict(),
        decided_by="PRIVATE-ENGINE",
        risk_score=85,
        razorpay_ref="PRIVATE-ORDER",
        human_override="APPROVE" if verdict == "HOLD" else None,
        resolved_by="resolver" if verdict == "HOLD" else None,
        approval_workflow={"maker": "maker", "votes": [{"subject": "voter"}]}
        if verdict == "HOLD"
        else None,
    )
    db.add(tx)
    return tx


@pytest.fixture
def cohort():
    Base.metadata.create_all(engine)
    owner = "user_" + uuid4().hex
    with SessionLocal() as db:
        add_case(db, owner, "BLOCK", at=START)
        add_case(db, owner, "HOLD")
        add_case(db, owner, "APPROVE", amount=2.01)
        add_case(db, owner, "APPROVE", at=END)
        add_case(db, owner, "APPROVE", at=START - timedelta(seconds=1))
        add_case(db, owner, "BLOCK", tag="simulation")
        add_case(db, "other_" + owner, "BLOCK")
        db.commit()
    return dict(owner=owner, start=START, end=END, size=3)


@pytest.fixture
def study(cohort):
    with SessionLocal() as db:
        frame, records = sample(db, **cohort)
    return prepare(frame, records, "synthetic")


def response(packet, name, choices):
    return {
        "packet_id": packet["packet_id"],
        "reviewer": name,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "answers": [
            dict(
                case_id=c["case_id"],
                verdict=vote,
                rationale="Evidence reviewed separately",
            )
            for c, vote in zip(packet["cases"], choices, strict=True)
        ],
    }


def by_index(packet, key, choices, name):
    return response(
        packet, name, [choices[key["aliases"][c["case_id"]]] for c in packet["cases"]]
    )


def test_owner_scope_original_decisions_and_blinding(study, cohort):
    key, packets = study
    assert key["frame"]["eligible"] == 3
    assert sorted(row["original"] for row in key["records"]) == [
        "APPROVE",
        "BLOCK",
        "HOLD",
    ]
    assert not set(key["keys"][0]["aliases"]) & set(key["keys"][1]["aliases"])
    for packet in packets:
        assert set(packet) == {"packet_id", "cases", "format"}
        assert packet["packet_id"] == canonical_hash(
            {k: v for k, v in packet.items() if k != "packet_id"}
        )
        raw = json.dumps(packet)
        for forbidden in (
            cohort["owner"],
            "PRIVATE-",
            "sender",
            "voter",
            "resolver",
            "maker",
            "APPROVE",
            "HOLD",
            "BLOCK",
            "risk_score",
            "submitted_by",
            "request_id",
            "payment",
            "reviewer",
        ):
            assert forbidden not in raw
        for row in key["records"]:
            assert row["source_id"] not in raw
        assert sorted(c["purchase"]["amount_paise"] for c in packet["cases"]) == [
            201,
            12345,
            12345,
        ]
        for c in packet["cases"]:
            assert set(c) == {"case_id", "purchase", "policy"}
            assert set(c["purchase"]) == {
                "merchant",
                "category",
                "amount_paise",
                "intent",
                "hour_utc",
            }
            assert (
                c["policy"]["active"] is True
            )  # Historical snapshot, not the retired row.


def test_single_read_only_snapshot_and_limits(cohort):
    statements = []

    def record(conn, cursor, sql, *args):
        statements.append(sql)

    with SessionLocal() as db:
        event.listen(engine, "before_cursor_execute", record)
        try:
            frame, rows = sample(db, **dict(cohort, size=2))
        finally:
            event.remove(engine, "before_cursor_execute", record)
        assert frame["eligible"] == 3 and len(rows) == 2
        assert not db.in_transaction()
        for changes in (
            {"size": 0},
            {"size": 4},
            {"size": 501},
            {"owner": "absent"},
            {"end": START},
            {"start": START.replace(tzinfo=None)},
            {"end": datetime.now(timezone.utc) + timedelta(hours=1)},
        ):
            with pytest.raises(ValueError):
                sample(db, **dict(cohort, **changes))
    if engine.dialect.name == "postgresql":
        assert statements.pop(0).startswith("SET LOCAL sentinel.scope")
        assert "REPEATABLE READ, READ ONLY" in statements[0]
    assert len(statements) == 3
    assert all(s.startswith("SELECT") for s in statements[1:])
    assert "decisions.verdict" not in statements[1]
    for field in (
        "transactions.raw_agent_goal",
        "decisions.razorpay_ref",
        "decisions.reasons",
        "decisions.resolution_reason",
        "policies.policy_json",
    ):
        assert field not in statements[2]


def test_cross_owner_snapshot_is_rejected(cohort):
    with SessionLocal() as db:
        p = (
            db.query(PolicyRecord)
            .filter_by(owner_human_id=cohort["owner"])
            .order_by(PolicyRecord.id)
            .first()
        )
        d = db.query(DecisionRecord).filter_by(policy_id=p.policy_id).one()
        d.policy_snapshot = dict(d.policy_snapshot, owner_human_id="other")
        db.commit()
        with pytest.raises(ValueError, match="Inconsistent"):
            sample(db, **cohort)


def test_independent_major_disagreements_require_fresh_blind_packet(study):
    key, (a, b) = study
    left = by_index(a, key["keys"][0], ["APPROVE", "HOLD", "BLOCK"], "first")
    right = by_index(b, key["keys"][1], ["APPROVE", "BLOCK", ABSTAIN], "second")
    context, c = compare(key, right, left)
    assert context["agreement"]["agreed"] == 1
    assert context["agreement"]["disputed"] == 1
    assert context["agreement"]["either_insufficient"] == 1
    assert context["agreement"]["cohen_kappa"] == pytest.approx(1 / 3)
    assert len(c["cases"]) == 2
    assert "rationale" not in json.dumps(c)
    assert not set(context["adjudication"]["aliases"]) & set(key["keys"][0]["aliases"])
    with pytest.raises(ValueError):
        score(key, context)
    with pytest.raises(ValueError):
        score(key, context, response(c, "SECOND", ["HOLD", "HOLD"]))
    final = by_index(c, context["adjudication"], [None, "BLOCK", ABSTAIN], "third")
    report = score(key, context, final)
    assert report["status"] == "incomplete" and report["insufficient"] == 1
    assert report["coverage"] == pytest.approx(2 / 3)
    assert report["adjudicated"] == 2 and report["auto_applied"] is False
    assert report["decision_quality"]["unsafe_approvals"]["eligible"] == 1
    assert report["decision_quality"]["unnecessary_restrictions"]["eligible"] == 1
    assert "Corner Market" not in json.dumps(report)
    assert "Evidence reviewed" not in json.dumps(report)
    with pytest.raises(ValueError, match="Different study"):
        score(dict(key, source="observed"), context, final)


@pytest.mark.parametrize("identity", ["sender", "ReSoLvEr", "voter", "maker", "FIRST"])
def test_rejects_review_participants_and_reused_identity(study, identity):
    key, (a, b) = study
    with pytest.raises(ValueError, match="distinct"):
        compare(
            key,
            response(a, "first", ["BLOCK"] * 3),
            response(b, identity, ["BLOCK"] * 3),
        )


@pytest.mark.parametrize(
    "bad",
    [
        "duplicate",
        "partial",
        "unknown",
        "empty",
        "unexpected",
        "invalid",
        "future",
        "naive",
        "preissue",
        "packet",
    ],
)
def test_rejects_invalid_returns(study, bad):
    key, (a, b) = study
    x = response(a, "first", ["HOLD"] * 3)
    y = response(b, "second", ["HOLD"] * 3)
    rows = x["answers"]
    if bad == "duplicate":
        rows[1] = rows[0]
    if bad == "partial":
        rows.pop()
    if bad == "unknown":
        rows[0]["case_id"] = "unknown"
    if bad == "empty":
        rows[0]["rationale"] = "   "
    if bad == "unexpected":
        rows[0]["score"] = 1
    if bad == "invalid":
        rows[0]["verdict"] = "PAID"
    if bad == "future":
        x["reviewed_at"] = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    if bad == "naive":
        x["reviewed_at"] = datetime.now().isoformat()
    if bad == "preissue":
        x["reviewed_at"] = NOW.isoformat()
    if bad == "packet":
        x = deepcopy(y)
    with pytest.raises(ValueError):
        compare(key, x, y)


def test_consensus_compares_against_original_without_human_override(study):
    key, (a, b) = study
    labels = ["BLOCK"] * 3
    context, c = compare(
        key, response(a, "first", labels), response(b, "second", labels)
    )
    assert c is None
    report = score(key, context)
    assert report["status"] == "complete"
    assert report["agreement_before_adjudication"]["cohen_kappa"] is None
    assert report["independent_by_recorded"]["BLOCK"] == {
        "APPROVE": 1,
        "HOLD": 1,
        "BLOCK": 1,
    }
    assert report["decision_quality"]["unsafe_approvals"]["error_paise"] == 201
    assert report["decision_quality"]["unnecessary_restrictions"]["rate"] is None


def test_all_abstain_is_never_a_clean_run(study):
    key, (a, b) = study
    labels = [ABSTAIN] * 3
    context, c = compare(
        key, response(a, "first", labels), response(b, "second", labels)
    )
    assert context["agreement"]["agreement_rate"] is None
    report = score(key, context, response(c, "third", labels))
    assert report["coverage"] == 0 and report["decision_quality"] is None
    assert report["status"] == "incomplete"


def test_operator_cli_end_to_end(cohort, tmp_path, monkeypatch, capsys):
    args = [
        "prepare",
        "--owner",
        cohort["owner"],
        "--start",
        START.isoformat(),
        "--end",
        END.isoformat(),
        "--source",
        "synthetic",
        "--size",
        "3",
        "--out",
        str(tmp_path / "study"),
    ]
    assert main(args) == 0
    assert main(args) == 1  # Never overwrite existing evidence.
    study = tmp_path / "study"
    assert study.stat().st_mode & 0o077 == 0
    for p in study.iterdir():
        assert p.stat().st_mode & 0o077 == 0
    key = study / "study.private.json"
    a, b = (json.loads((study / f"review-{role}.json").read_text()) for role in "ab")
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    first.write_text(json.dumps(response(a, "reader-1", ["APPROVE"] * 3)))
    second.write_text(json.dumps(response(b, "reader-2", ["HOLD"] * 3)))
    monkeypatch.delenv("SENTINEL_DATABASE_URL")
    assert (
        main(
            [
                "compare",
                "--study",
                str(key),
                "--first",
                str(first),
                "--second",
                str(second),
                "--out",
                str(tmp_path / "round"),
            ]
        )
        == 2
    )
    assert not (tmp_path / "round/report.json").exists()
    c = json.loads((tmp_path / "round/review-c.json").read_text())
    third = tmp_path / "third.json"
    third.write_text(json.dumps(response(c, "reader-3", ["BLOCK"] * 3)))
    final = [
        "finalize",
        "--study",
        str(key),
        "--third",
        str(third),
        "--round",
        str(tmp_path / "round/round.private.json"),
        "--out",
        str(tmp_path / "result"),
    ]
    assert main(final) == 0
    report = json.loads((tmp_path / "result/report.json").read_text())
    assert report["status"] == "complete"
    assert report["adjudicated"] == report["scored"] == 3
    assert len(report["response_hashes"]) == 3
    verify = [
        "verify",
        "--study",
        str(key),
        "--first",
        str(first),
        "--second",
        str(second),
        "--report",
        str(tmp_path / "result/report.json"),
    ]
    assert main(verify) == 1
    verify += [
        "--round",
        str(tmp_path / "round/round.private.json"),
        "--third",
        str(third),
    ]
    assert main(verify) == 0
    first.write_text(
        first.read_text().replace("Evidence reviewed", "Changed rationale")
    )
    assert main(verify) == 1
    key.write_text(key.read_text().replace("synthetic", "observed"))
    final[-1] = str(tmp_path / "invalid")
    assert main(final) == 1
    assert not (tmp_path / "invalid").exists()
    output = capsys.readouterr()
    assert cohort["owner"] not in output.out + output.err


def test_duplicate_json_fields_refused(tmp_path, capsys):
    from app.eval.review_cli import _read

    p = tmp_path / "input.json"
    p.write_text('{"answers":[{"verdict":"APPROVE","verdict":"BLOCK"}]}')
    with pytest.raises(ValueError, match="Duplicate"):
        _read(p)


def test_unresolved_bounds_match_every_possible_completion():
    from itertools import product
    from app.eval.blind_review import _possible_rates

    # Each unresolved decision may be eligible (always an error for one
    # group, always correct for the other), or irrelevant to this metric.
    for n in range(4):
        for k in range(n + 1):
            for errors, correct in product(range(4), repeat=2):
                result = _possible_rates({"eligible": n, "errors": k}, errors, correct)
                rates = [
                    (k + i) / (n + i + j)
                    for i in range(errors + 1)
                    for j in range(correct + 1)
                    if n + i + j
                ]
                assert result["rate_if_defined"] == (
                    [min(rates), max(rates)] if rates else None
                )
                assert result["eligible_min"] == n
                assert result["eligible_max"] == n + errors + correct
                assert result["errors_min"] == k
                assert result["errors_max"] == k + errors


def test_unresolved_approval_cannot_vanish_from_risk(study):
    key, (a, b) = study
    labels = [
        ABSTAIN if row["original"] == "APPROVE" else "BLOCK" for row in key["records"]
    ]
    context, c = compare(
        key,
        by_index(a, key["keys"][0], labels, "one"),
        by_index(b, key["keys"][1], labels, "two"),
    )
    report = score(key, context, response(c, "three", [ABSTAIN]))
    assert report["decision_quality"]["unsafe_approvals"]["rate"] == 0
    assert report["unresolved_sensitivity"]["unsafe_approvals"] == {
        "eligible_min": 2,
        "eligible_max": 3,
        "errors_min": 0,
        "errors_max": 1,
        "rate_if_defined": [0, 1 / 3],
    }
    assert report["unresolved_sensitivity"]["unnecessary_restrictions"][
        "rate_if_defined"
    ] == [0, 0]
    assert report["decision_quality"]["unnecessary_restrictions"]["rate"] is None


def test_html_escapes_evidence_and_binds_only_review_script(study):
    from base64 import b64encode
    from hashlib import sha256
    from app.eval.review_page import render
    import re

    key, (packet, _) = study
    attack = "</script><img src=x onerror=alert(1)> & __LOGIC__"
    packet["cases"][0]["purchase"]["merchant"] = attack
    with pytest.raises(ValueError, match="changed"):
        render(packet, "synthetic")
    packet["packet_id"] = canonical_hash(
        {"format": packet["format"], "cases": packet["cases"]}
    )
    page = render(packet, "synthetic").decode()
    assert attack not in page and "<img" not in page
    assert "PRIVATE-" not in page and key["records"][0]["source_id"] not in page
    assert "default-src 'none'" in page and "connect-src 'none'" in page
    payload = re.search(r'id="packet">(.*?)</script>', page, re.S).group(1)
    assert json.loads(payload) == packet
    scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
    assert len(scripts) == 1
    digest = b64encode(sha256(scripts[0].encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in page


def test_reject_missing_snapshot_fields_and_malformed_lists(cohort):
    with SessionLocal() as db:
        policy = (
            db.query(PolicyRecord)
            .filter_by(owner_human_id=cohort["owner"])
            .order_by(PolicyRecord.id)
            .first()
        )
        decision = db.query(DecisionRecord).filter_by(policy_id=policy.policy_id).one()
        original = decision.policy_snapshot
        for change in [
            {"time_window": {}},
            {"active": "false"},
            {"blocked_merchants": {"hidden": "information"}},
            {"allowed_merchants": {}},
            {"allowed_categories": "grocery"},
        ]:
            decision.policy_snapshot = dict(original, **change)
            db.commit()
            with pytest.raises(ValueError, match="Inconsistent"):
                sample(db, **cohort)


def test_demo_and_reproduction_without_database(tmp_path, monkeypatch):
    monkeypatch.delenv("SENTINEL_DATABASE_URL")
    issued = tmp_path / "issued"
    assert main(["demo", "--out", str(issued)]) == 0
    study = issued / "study.private.json"
    digest = json.loads(study.read_text())["sha256"]
    answers = []
    for role in "ab":
        packet = json.loads((issued / f"review-{role}.json").read_text())
        assert len(packet["cases"]) == 6
        path = tmp_path / f"{role}.json"
        path.write_text(json.dumps(response(packet, role, ["HOLD"] * 6)))
        answers.append(str(path))
    inputs = ["--study", str(study), "--first", answers[1], "--second", answers[0]]
    report = tmp_path / "report"
    assert main(["compare", *inputs, "--out", str(report)]) == 0
    view = report / "report.html"
    assert view.stat().st_mode & 0o077 == 0
    html = view.read_text()
    assert "Synthetic exercise" in html and "<script" not in html
    assert "Cedar Market" not in html and "Evidence reviewed" not in html
    verify = [
        "verify",
        *inputs,
        "--report",
        str(report / "report.json"),
        "--expected-study",
        digest,
    ]
    assert main(verify) == 0
    assert main(verify[:-1] + ["changed"]) == 1
    assert main(verify[:-1] + [""]) == 1
    assert main(verify + ["--third", answers[0]]) == 1
    for path, old, new in [
        (issued / "review-b.html", "Review purchase requests", "Changed instructions"),
        (issued / "review-a.json", "Cedar Market", "Changed Market"),
        (report / "report.json", '"scored": 6', '"scored": 0'),
        (view, "Synthetic exercise", "Observed"),
    ]:
        original = path.read_text()
        assert old in original
        path.write_text(original.replace(old, new))
        assert main(verify) == 1
        path.write_text(original)
    assert main(verify) == 0


def test_private_file_errors_disclose_no_input(tmp_path, capsys, monkeypatch):
    from app.eval import review_cli

    secret = "not-for-the-console"
    study = tmp_path / secret
    study.write_text(secret)
    args = [
        "compare",
        "--study",
        str(study),
        "--first",
        secret,
        "--second",
        secret,
        "--out",
        secret,
    ]
    assert main(args) == 1
    assert secret not in capsys.readouterr().err
    monkeypatch.setattr(review_cli, "MAX_BYTES", 8)
    assert main(args) == 1
    assert "exceeds" in capsys.readouterr().err
    assert main(["demo", "--out", str(tmp_path / "small")]) == 1
    assert not list((tmp_path / "small").iterdir())


def test_identifier_mentions_are_flagged_without_changing_policy_evidence(cohort):
    with SessionLocal() as db:
        policy = (
            db.query(PolicyRecord)
            .filter_by(owner_human_id=cohort["owner"])
            .order_by(PolicyRecord.id)
            .first()
        )
        tx = db.query(TransactionRecord).filter_by(agent_id=policy.agent_id).one()
        name = "Market " + policy.agent_id.upper()
        tx.merchant_name = name
        db.commit()
        frame, records = sample(db, **cohort)
        assert frame["possible_identifier_mentions"] == 1
        assert frame["sample_agents"] == 3
        assert frame["sample_merchant_names"] == 2
        assert name in [row["evidence"]["purchase"]["merchant"] for row in records]
        assert name not in json.dumps(frame)
