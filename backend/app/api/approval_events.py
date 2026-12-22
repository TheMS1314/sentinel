"""Admin-only approval delivery monitoring and audited dead-letter replay."""

from typing import Literal
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func
from app.api.operations import AlertRetry
from app.core.approval_events import targets
from app.core.auth import Principal, require_api_key, assert_current_principal
from app.core.intelligence import processing_time, control_event, utc
from app.core.locking import agent_transaction
from app.core.operations import MONITOR_LOCK
from app.core.rate_limit import enforce_rate_limit
from app.models.db import get_session, ApprovalDelivery as Delivery, RiskControlEvent

router = APIRouter(
    prefix="/ops/approval-events",
    dependencies=[Depends(require_api_key), Depends(enforce_rate_limit)],
)


def view(row, configured):
    config = configured.get(row.destination)
    return dict(
        event_id=row.event_id,
        request_id=row.request_id,
        kind=row.kind,
        channel=config[2] if config else "disconnected",
        state=row.state,
        attempts=row.attempts,
        last_error=row.last_error,
        created_at=utc(row.created_at),
        next_attempt_at=utc(row.next_attempt_at) if row.state == "pending" else None,
        delivered_at=utc(row.delivered_at) if row.delivered_at else None,
    )


@router.get("")
def events(
    state: Literal["pending", "processing", "failed", "delivered", "cancelled"]
    | None = None,
    request_id: str | None = None,
    db: Session = Depends(get_session),
    principal: Principal = Depends(require_api_key),
):
    principal.require("admin")
    config = targets()
    query = db.query(Delivery)
    if request_id:
        query = query.filter_by(request_id=request_id)
    counts = dict(
        query.with_entities(Delivery.state, func.count()).group_by(Delivery.state)
    )
    if state:
        query = query.filter_by(state=state)
    return dict(
        channels=[entry[2] for entry in config.values()],
        counts=counts,
        items=[
            view(r, config)
            for r in query.order_by(
                Delivery.created_at.desc(), Delivery.event_id
            ).limit(100)
        ],
    )


@router.get("/{event_id}")
def detail(
    event_id: str,
    db: Session = Depends(get_session),
    principal: Principal = Depends(require_api_key),
):
    principal.require("admin")
    row = db.get(Delivery, event_id)
    if not row:
        raise HTTPException(404, "Unknown approval event")
    history = (
        db.query(RiskControlEvent)
        .filter(
            RiskControlEvent.entity_id == event_id,
            RiskControlEvent.kind.in_(("approval_delivery", "approval_retry")),
        )
        .order_by(RiskControlEvent.id.desc())
        .limit(100)
    )
    return dict(
        **view(row, targets()),
        history=[
            dict(actor=r.actor_id, kind=r.kind, at=utc(r.created_at), result=r.after)
            for r in history
        ],
    )


@router.post("/{event_id}/retry")
def retry(
    event_id: str,
    body: AlertRetry,
    db: Session = Depends(get_session),
    principal: Principal = Depends(require_api_key),
):
    principal.require("admin")
    with agent_transaction(db, MONITOR_LOCK):
        assert_current_principal(principal, db)
        row = db.query(Delivery).filter_by(event_id=event_id).with_for_update().first()
        if not row:
            raise HTTPException(404, "Unknown approval event")
        if row.state != "failed" or row.destination not in targets():
            raise HTTPException(
                409, "Retry requires a failed event and its original destination"
            )
        row.state, row.attempts, row.next_attempt_at = "pending", 0, processing_time(db)
        row.lease_token = row.lease_expires_at = row.last_error = None
        control_event(
            db,
            principal.subject,
            "approval_retry",
            event_id,
            None,
            dict(reason=body.reason),
        )
    return {"event_id": event_id, "state": "pending"}
