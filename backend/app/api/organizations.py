"""Organization directory. Each team has one immutable owner scope."""

import uuid
from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from sqlalchemy.orm import Session
from app.core.auth import (
    require_api_key,
    Principal,
    reader_session,
    assert_current_principal,
)
from app.api.authority import authorize
from app.core.credential_admin import AUTH_LOCK
from app.core.rate_limit import enforce_rate_limit
from app.core.schemas import StrictModel, ID
from app.core.intelligence import control_event
from app.core.locking import agent_transaction
from app.models.db import Organization, Team, get_session

router = APIRouter(
    prefix="/organizations",
    dependencies=[Depends(require_api_key), Depends(enforce_rate_limit)],
)


class Name(StrictModel):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$")


@router.post("", status_code=201)
def create_organization(
    body: Name,
    db: Session = Depends(get_session),
    principal: Principal = Depends(require_api_key),
):
    authorize(principal)
    with agent_transaction(db, AUTH_LOCK):
        assert_current_principal(principal, db)
        if db.query(Organization).filter_by(name=body.name).first():
            raise HTTPException(409, "Organization name already in use")
        key = "org_" + uuid.uuid4().hex
        result = dict(organization_id=key, name=body.name)
        db.add(Organization(**result, created_by=principal.subject))
        control_event(db, principal.subject, "organization_created", key, None, result)
    return result


@router.post("/{organization_id}/teams", status_code=201)
def create_team(
    organization_id: ID,
    body: Name,
    db: Session = Depends(get_session),
    principal: Principal = Depends(require_api_key),
):
    authorize(principal)
    with agent_transaction(db, AUTH_LOCK):
        assert_current_principal(principal, db)
        if db.get(Organization, organization_id) is None:
            raise HTTPException(404, "Unknown organization")
        if (
            db.query(Team)
            .filter_by(organization_id=organization_id, name=body.name)
            .first()
        ):
            raise HTTPException(409, "Team name already in use")
        key = "orgteam:" + uuid.uuid4().hex
        result = dict(organization_id=organization_id, team_id=key, name=body.name)
        db.add(Team(**result, created_by=principal.subject))
        control_event(db, principal.subject, "team_created", key, None, result)
    return result


@router.get("")
def directory(
    db: Session = Depends(reader_session),
    principal: Principal = Depends(require_api_key),
):
    principal.require("admin", "owner", "reviewer")
    query = db.query(Organization, Team).outerjoin(
        Team, Organization.organization_id == Team.organization_id
    )
    if principal.role != "admin":
        query = query.filter(Team.team_id == principal.owner_id)
    organizations = {}
    for org, team in query.order_by(Organization.name, Team.name):
        item = organizations.setdefault(
            org.organization_id,
            dict(organization_id=org.organization_id, name=org.name, teams=[]),
        )
        if team:
            item["teams"].append(dict(team_id=team.team_id, name=team.name))
    return list(organizations.values())
