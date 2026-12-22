from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import Mock

import pytest
from app.api.budgets import ApprovalRules
from app.core.auth import Principal
from app.core.orchestrator import ConflictError, SentinelOrchestrator
from app.core import approvals
from app.core.intelligence import dispatch_authority
from app.models.db import (
    BudgetPlan,
    DecisionRecord,
    PaymentRecord,
    SessionLocal,
    ReviewEvent,
    RiskControlEvent,
)
from test_budgets import estate as estate, evaluator, limits
from test_intelligence import request, uid
from test_organizations import create, issue, registry as registry

RULES = dict(review_from=10000, dual_from=20000, escalate_minutes=5, expire_minutes=10)


def publish(estate, version=1, rules=RULES, organization=100000):
    db, org, teams, _ = estate
    data = limits(teams, organization=organization)
    if rules:
        data["teams"][teams[0]]["approvals"] = rules
    db.add(
        BudgetPlan(
            organization_id=org, version=version, published_by="admin", limits=data
        )
    )
    db.commit()


def submit(estate, amount=200):
    db, _, _, policies = estate
    p = policies[0]
    return evaluator(db).evaluate_transaction(
        p, request(p, amount=amount), actor_id="maker"
    )


def vote(db, rid, team, role="reviewer", actor="alice", verdict="APPROVE"):
    return evaluator(db).resolve_hold(
        rid, verdict, reviewer_id=actor, reviewer_principal=Principal(actor, role, team)
    )


@pytest.mark.parametrize(
    "changes",
    [
        dict(dual_from=9999),
        dict(expire_minutes=5),
        dict(review_from=True),
        dict(escalate_minutes=0),
        dict(expire_minutes=10081),
    ],
)
def test_rules(changes):
    with pytest.raises(ValueError):
        ApprovalRules(**(RULES | changes))


@pytest.mark.parametrize(
    "amount,result,count",
    [
        (99.99, "APPROVE", 0),
        (100, "HOLD", 1),
        (199.99, "HOLD", 1),
        (200, "HOLD", 2),
        (1001, "BLOCK", 0),
    ],
)
def test_boundaries(estate, amount, result, count):
    publish(estate)
    db, _, teams, _ = estate
    d = submit(estate, amount)
    assert d.verdict == result
    state = (
        db.query(DecisionRecord)
        .filter_by(request_id=d.request_id)
        .one()
        .approval_workflow
    )
    assert (state["required"] if state else 0) == count
    if count == 1:
        vote(db, d.request_id, teams[0])
        assert db.get(PaymentRecord, d.request_id).amount_paise == round(amount * 100)


def test_independence_and_final_budget_check(estate):
    publish(estate)
    db, _, teams, _ = estate
    rid = submit(estate).request_id
    for role, actor, team in [
        ("owner", "bob", teams[0]),
        ("reviewer", "maker", teams[0]),
        ("reviewer", "alice", teams[1]),
        ("admin", "root", ""),
    ]:
        with pytest.raises(ConflictError):
            vote(db, rid, team, role, actor)
    assert vote(db, rid, teams[0])["status"] == "awaiting_second_approval"
    assert db.get(PaymentRecord, rid) is None
    assert db.query(ReviewEvent).filter_by(request_id=rid).count() == 0
    for actor in ["alice", "maker"]:
        with pytest.raises(ConflictError):
            vote(db, rid, teams[0], "owner", actor)
    publish(estate, 2, organization=19999)
    with pytest.raises(ConflictError, match="organization"):
        vote(db, rid, teams[0], "owner", "bob")
    assert db.get(PaymentRecord, rid) is None
    vote(db, rid, teams[0], "owner", "bob", "BLOCK")
    assert db.query(ReviewEvent).filter_by(request_id=rid).one().verdict == "BLOCK"


def test_deadlines(estate, monkeypatch):
    publish(estate)
    db, _, teams, _ = estate
    rid = submit(estate).request_id
    state = db.query(DecisionRecord).filter_by(request_id=rid).one().approval_workflow
    monkeypatch.setattr(
        approvals,
        "processing_time",
        lambda _: datetime.fromisoformat(state["escalate_at"]),
    )
    with pytest.raises(ConflictError, match="admin"):
        vote(db, rid, teams[0])
    assert vote(db, rid, "", "admin", "root")["status"] == "awaiting_second_approval"
    monkeypatch.setattr(
        approvals,
        "processing_time",
        lambda _: datetime.fromisoformat(state["expires_at"]),
    )
    with pytest.raises(ConflictError, match="expired"):
        vote(db, rid, "", "admin", "other")
    assert db.get(PaymentRecord, rid) is None


def test_terms_cannot_be_weakened(estate):
    publish(estate)
    db, _, teams, _ = estate
    rid = submit(estate).request_id
    publish(estate, 2, None)
    with pytest.raises(ConflictError, match="changed"):
        vote(db, rid, teams[0])


def test_concurrent_votes(estate):
    publish(estate)
    db, _, teams, _ = estate
    rid = submit(estate).request_id

    def cast(i):
        with SessionLocal() as session:
            try:
                vote(session, rid, teams[0], "reviewer" if i < 4 else "owner", str(i))
                return True
            except ConflictError:
                return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(cast, range(4))) == 1
        assert sum(pool.map(cast, range(4, 8))) == 1
    assert db.get(PaymentRecord, rid).amount_paise == 20000
    assert (
        db.query(RiskControlEvent)
        .filter_by(entity_id=rid, kind="approval_vote")
        .count()
        == 2
    )
    assert db.query(ReviewEvent).filter_by(request_id=rid).count() == 1


def test_registry_and_revocation(registry, monkeypatch):
    c, h = registry
    dispatch = Mock(return_value={"status": "mock"})
    monkeypatch.setattr(SentinelOrchestrator, "dispatch_payment", dispatch)
    org = create(c, h, "/organizations", dict(name="Approval pilot"))["organization_id"]
    url = "/organizations/" + org
    team = create(c, h, url + "/teams", dict(name="Finance"))["team_id"]
    owner = issue(c, h, "owner-one", "owner", team)
    other = issue(c, h, "owner-two", "owner", team)
    reviewer = issue(c, h, "checker", "reviewer", team)
    agent = "org-test-" + uid()
    create(
        c,
        owner,
        "/policies",
        dict(
            agent_id=agent, owner_human_id=team, time_window_start=0, time_window_end=23
        ),
        200,
    )
    robot = issue(c, h, "robot", "agent", team, [agent])
    foreign_team = create(c, h, url + "/teams", dict(name="Other"))["team_id"]
    foreign = issue(c, h, "foreign", "reviewer", foreign_team)
    data = limits([team, foreign_team])
    data["teams"][team]["approvals"] = RULES
    try:
        create(c, h, url + "/budget", dict(expected_version=0, **data), 200)
        create(
            c,
            h,
            url + "/budget",
            dict(expected_version=1, **limits([team, foreign_team])),
            409,
        )
        completed = None
        for revoke in [False, True]:
            rid = uid()
            d = create(
                c,
                owner,
                "/transactions/evaluate",
                dict(
                    request_id=rid,
                    agent_id=agent,
                    merchant_name="Shop",
                    merchant_category="grocery",
                    amount=200,
                    stated_intent="buy weekly groceries",
                ),
                200,
            )
            assert d["verdict"] == "HOLD"
            endpoint = "/holds/" + rid + "/resolve"
            body = dict(human_verdict="APPROVE", reason="Invoice checked")
            assert (
                create(c, reviewer, endpoint, body, 200)["status"]
                == "awaiting_second_approval"
            )
            row = c.get(
                "/transactions", params=dict(agent_id=agent), headers=owner
            ).json()[0]
            assert (
                row["approval"]["next_role"] == "owner"
                and "maker" not in row["approval"]
            )
            assert c.get("/holds/" + rid + "/history", headers=robot).status_code == 403
            assert (
                c.get("/holds/" + rid + "/history", headers=foreign).status_code == 404
            )
            create(c, owner, endpoint, body, 409)
            if revoke:
                create(
                    c,
                    h,
                    "/credentials",
                    dict(subject="checker", action="revoke", expected_version=1),
                    200,
                )
                create(c, other, endpoint, body, 409)
                with SessionLocal() as db:
                    assert "credential changed" in dispatch_authority(db, completed)
            else:
                create(c, other, endpoint, body, 200)
                completed = rid
                with SessionLocal() as db:
                    assert dispatch_authority(db, rid) is None
                history = c.get("/holds/" + rid + "/history", headers=other).json()
                assert [v["subject"] for v in history["workflow"]["votes"]] == [
                    "checker",
                    "owner-two",
                ]
                assert history["resolution"] == "APPROVE"
            assert dispatch.call_count == 1
    finally:
        with SessionLocal() as db:
            db.query(BudgetPlan).filter_by(organization_id=org).delete()
            db.commit()


def test_dispatch_window_capped_by_review_expiry(estate, monkeypatch):
    monkeypatch.setenv("SENTINEL_APPROVAL_TTL_SECONDS", "3600")
    publish(estate)
    db, _, teams, _ = estate
    rid = submit(estate, 100).request_id
    vote(db, rid, teams[0])
    state = db.query(DecisionRecord).filter_by(request_id=rid).one().approval_workflow
    assert approvals.utc(
        db.get(PaymentRecord, rid).dispatch_expires_at
    ) == datetime.fromisoformat(state["expires_at"])


def test_scenario_hold_cannot_create_payment_on_review(estate):
    db, _, teams, policies = estate
    publish(estate)
    p = policies[0]
    held = evaluator(db).evaluate_transaction(
        p, request(p, amount=100), "well_behaved", execute_payment=False
    )
    assert held.verdict == "HOLD"
    with pytest.raises(ConflictError, match="Scenario"):
        vote(db, held.request_id, teams[0])
    assert db.get(PaymentRecord, held.request_id) is None
