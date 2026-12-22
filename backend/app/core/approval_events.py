"""Approval outbox. Only the worker performs network I/O."""

import asyncio
from datetime import datetime
import hashlib
import json
import logging
import os
from urllib.parse import urlsplit
import uuid

from sqlalchemy import update
from app.core.intelligence import control_event, processing_time, utc
from app.core.operations import claim_delivery, finish_delivery, send_signed
from app.models.db import ApprovalDelivery as Delivery, SessionLocal

logger = logging.getLogger(__name__)
TIMERS = ("approval.escalated", "approval.expired")


def targets():
    """Operator-managed destinations only. Never accept URLs in a request."""
    result = {}
    allowed = {
        h.strip().lower()
        for h in os.getenv("SENTINEL_APPROVAL_ALLOWED_HOSTS", "").split(",")
        if h.strip()
    }
    for channel in ("WEBHOOK", "SLACK"):
        url = os.getenv(f"SENTINEL_APPROVAL_{channel}_URL", "")
        if not url:
            continue
        parsed = urlsplit(url)
        secret = os.getenv("SENTINEL_APPROVAL_SIGNING_SECRET", "")
        if (
            parsed.scheme != "https"
            or parsed.hostname not in allowed
            or parsed.username is not None
            or parsed.fragment
            or "\\" in url
            or not url.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)
            or len(secret) < 32
            or parsed.port == 0
        ):
            raise ValueError(
                "Approval notifications require allowlisted HTTPS and a 32+ character secret"
            )
        key = hashlib.sha256((channel + "|" + url).encode()).hexdigest()
        result[key] = (url, secret, channel)
    return result


def enqueue(db, request_id, state, kind):
    if not state:
        return
    now = utc(processing_time(db))
    if kind in ("approval.approved", "approval.blocked"):
        db.execute(
            update(Delivery)
            .where(
                Delivery.request_id == request_id,
                Delivery.kind.in_(TIMERS),
                Delivery.state.in_(("pending", "processing", "failed")),
            )
            .values(state="cancelled", lease_token=None, lease_expires_at=None)
        )
    for destination, (_, _, channel) in targets().items():
        schedule = [(kind, now)]
        if kind == "approval.requested":
            schedule.extend(
                [
                    (TIMERS[0], datetime.fromisoformat(state["escalate_at"])),
                    (TIMERS[1], datetime.fromisoformat(state["expires_at"])),
                ]
            )
        for name, due in schedule:
            event_id = uuid.uuid4().hex
            payload = dict(
                schema_version=1,
                event_id=event_id,
                type=name,
                request_id=request_id,
                effective_at=due.isoformat(),
                expires_at=state["expires_at"],
                required=state["required"],
            )
            if channel == "SLACK":
                payload = {
                    "text": f"SENTINEL {name} · Request {request_id} · Event {event_id}"
                }
            db.add(
                Delivery(
                    event_id=event_id,
                    destination=destination,
                    request_id=request_id,
                    kind=name,
                    payload=payload,
                    next_attempt_at=due,
                    created_at=now,
                )
            )


def deliver(db, destination, config):
    claimed = claim_delivery(db, Delivery, destination=destination)
    if not claimed:
        return False
    event_id, token, payload, attempt = claimed
    url, secret, _ = config
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    error = send_signed(
        url, secret, event_id, raw, os.getenv("SENTINEL_APPROVAL_CA_BUNDLE")
    )
    if finish_delivery(db, Delivery, event_id, token, attempt, error):
        control_event(
            db,
            "system",
            "approval_delivery",
            event_id,
            None,
            dict(attempt=attempt, error=error, delivered=error is None),
        )
    db.commit()
    return True


def cycle(destination, config):
    with SessionLocal() as db:
        return deliver(db, destination, config)


async def worker(stop, destination, config):
    while not stop.is_set():
        try:
            if await asyncio.to_thread(cycle, destination, config):
                continue
        except Exception as exc:
            logger.warning("Approval worker unavailable (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            pass
