"""End-to-end authorization from the real credential registry, including legacy keys."""

import json
import uuid
import pytest
from fastapi.testclient import TestClient
from app.api.main import app
from app.core.credential_admin import bootstrap
from app.models.db import (
    Base,
    SessionLocal,
    engine,
    Organization,
    Team,
    PolicyRecord,
    ServiceCredential,
    RiskControlEvent,
)


@pytest.fixture
def registry(monkeypatch):
    Base.metadata.create_all(engine)
    key = "admin-" + uuid.uuid4().hex
    monkeypatch.setenv("SENTINEL_AUTH_BACKEND", "database")
    monkeypatch.setenv(
        "SENTINEL_CREDENTIALS",
        json.dumps([dict(key=key, subject="org-admin", role="admin")]),
    )
    with SessionLocal() as db:
        db.query(ServiceCredential).delete()
        db.commit()
        bootstrap(db)
    try:
        yield TestClient(app), {"X-API-Key": key}
    finally:
        with SessionLocal() as db:
            db.query(PolicyRecord).filter(
                PolicyRecord.agent_id.like("org-test-%")
            ).delete()
            for table in (Team, Organization, ServiceCredential):
                db.query(table).delete()
            db.commit()


def create(client, auth, url, body, code=201):
    response = client.post(url, headers=auth, json=body)
    assert response.status_code == code, response.text
    return response.json()


def team(client, auth, name):
    org = create(client, auth, "/organizations", dict(name=name))
    url = "/organizations/" + org["organization_id"] + "/teams"
    return create(client, auth, url, dict(name="Research"))["team_id"]


def issue(c, h, subject, role, owner, agents=None, code=200):
    result = create(
        c,
        h,
        "/credentials",
        dict(
            action="create",
            expected_version=0,
            subject=subject,
            role=role,
            owner_id=owner,
            agent_ids=agents or [],
        ),
        code,
    )
    if code == 200:
        return {"X-API-Key": result["credential"]}


def test_team_scoping_and_legacy_workload(registry):
    c, h = registry
    a, b = team(c, h, "Alpha"), team(c, h, "Beta")
    owner = issue(c, h, "a-owner", "owner", a)
    reviewer = issue(c, h, "b-review", "reviewer", b)
    legacy = issue(c, h, "legacy-workload", "agent", "", ["org-test-a"])
    for scope, suffix in [(a, "a"), (b, "b")]:
        create(
            c,
            h,
            "/policies",
            dict(agent_id="org-test-" + suffix, owner_human_id=scope),
            200,
        )
    robot = issue(c, h, "a-robot", "agent", a, ["org-test-a"])
    assert [r["name"] for r in c.get("/organizations", headers=owner).json()] == [
        "Alpha"
    ]
    assert [r["name"] for r in c.get("/organizations", headers=reviewer).json()] == [
        "Beta"
    ]
    assert c.get("/organizations", headers=robot).status_code == 403
    assert c.get("/organizations").status_code == 401
    assert c.get("/policies", headers=legacy).json() == []
    for who in (owner, robot):
        assert [r["agent_id"] for r in c.get("/policies", headers=who).json()] == [
            "org-test-a"
        ]
        assert c.get("/policies/org-test-a/budget", headers=who).status_code == 200
        for url in ("/policies/org-test-b", "/policies/org-test-b/budget"):
            assert c.get(url, headers=who).status_code == 403
    for who in (legacy, reviewer):
        assert c.get("/policies/org-test-a", headers=who).status_code == 403
    create(c, owner, "/organizations", dict(name="Denied"), 403)
    create(c, reviewer, "/policies", dict(agent_id="org-test-b", owner_human_id=b), 403)
    create(c, owner, "/policies", dict(agent_id="org-test-b", owner_human_id=a), 403)
    create(c, owner, "/policies", dict(agent_id="org-test-b", owner_human_id=b), 403)
    create(
        c,
        h,
        "/credentials",
        dict(subject="a-owner", action="revoke", expected_version=1),
        200,
    )
    assert c.get("/organizations", headers=owner).status_code == 401


def test_membership_constraints_and_audit(registry):
    c, h = registry
    a, b = team(c, h, "Alpha"), team(c, h, "Beta")
    create(c, h, "/organizations", dict(name=" Alpha "), 409)
    create(c, h, "/organizations/missing/teams", dict(name="Team"), 404)
    create(c, h, "/organizations", dict(name=" "), 422)
    issue(c, h, "bad-admin", "admin", a, code=422)
    issue(c, h, "unknown", "owner", "orgteam:missing", code=422)
    issue(c, h, "missing", "agent", a, ["org-test-none"], 422)
    create(c, h, "/policies", dict(agent_id="org-test-b", owner_human_id=b), 200)
    issue(c, h, "mixed", "agent", a, ["org-test-b"], 422)
    issue(c, h, "unbound", "agent", "", ["org-test-b"], 422)
    issue(c, h, "member", "reviewer", a)
    create(
        c,
        h,
        "/credentials",
        dict(
            action="scope",
            subject="member",
            role="reviewer",
            owner_id=b,
            expected_version=1,
        ),
        409,
    )
    with SessionLocal() as db:
        assert (
            db.query(RiskControlEvent)
            .filter_by(kind="team_created", entity_id=a)
            .count()
            == 1
        )
        assert db.get(ServiceCredential, "member").owner_id == a


def test_siblings_are_separate(registry):
    c, h = registry
    org = create(c, h, "/organizations", dict(name="Org"))
    url = "/organizations/" + org["organization_id"] + "/teams"
    a = create(c, h, url, dict(name="Alpha"))
    create(c, h, url, dict(name="Beta"))
    create(c, h, url, dict(name="Alpha"), 409)
    owner = issue(c, h, "o", "owner", a["team_id"])
    assert len(c.get("/organizations", headers=h).json()[0]["teams"]) == 2
    assert c.get("/organizations", headers=owner).json()[0]["teams"] == [
        dict(name="Alpha", team_id=a["team_id"])
    ]
