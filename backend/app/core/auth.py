"""Scoped service credentials and revocable HttpOnly browser sessions.

SENTINEL_CREDENTIALS is a JSON list of {key, subject, role, owner_id, agent_ids}.
Roles: admin, owner, reviewer, agent. Legacy shared key is development-only.
"""

from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from sqlalchemy import bindparam, select
from fastapi import Request, HTTPException
from app.models.db import SessionLocal, BrowserSession, ServiceCredential
from app.core.intelligence import processing_time, utc

RESERVED_SUBJECTS = frozenset({"internal", "legacy", "system", "privileged-operator"})
DEV_DEFAULT_KEY = "dev-only-insecure-key-change-me"


@dataclass(frozen=True)
class Principal:
    subject: str
    role: str
    owner_id: str = ""
    agent_ids: tuple = ()
    credential_version: int = 1

    def require(self, *roles):
        if self.role not in roles:
            raise HTTPException(403, "Insufficient permissions")

    def permits_policy(self, row):
        """Check scope against an active policy row already read from the database."""
        if self.role == "admin":
            return True
        if self.role == "agent":
            if row.agent_id not in self.agent_ids:
                return False
            if not self.owner_id:
                return not row.owner_human_id.startswith("orgteam:")
        return row.owner_human_id == self.owner_id

    def permits_agent(self, agent_id, db):
        if self.role == "admin":
            return True
        if self.role == "agent":
            if agent_id not in self.agent_ids:
                return False
            from app.models.db import PolicyRecord

            return (
                agent_policies(self, db)
                .filter(PolicyRecord.agent_id == agent_id)
                .first()
                is not None
            )
        from app.models.db import PolicyRecord

        return (
            db.query(PolicyRecord)
            .filter_by(agent_id=agent_id, owner_human_id=self.owner_id)
            .first()
            is not None
        )


def credentials():
    configured = json.loads(os.environ.get("SENTINEL_CREDENTIALS", "[]"))
    if configured:
        if len({r.get("subject") for r in configured}) != len(configured) or len(
            {r.get("key") for r in configured}
        ) != len(configured):
            raise RuntimeError("Credential subjects and keys must be unique")
        for row in configured:
            if (
                not isinstance(row.get("subject"), str)
                or not row["subject"].strip()
                or row["subject"] in RESERVED_SUBJECTS
                or not isinstance(row.get("key"), str)
                or len(row.get("key", "")) < 32
                or not row["key"].isascii()
                or row.get("role") not in ("admin", "owner", "reviewer", "agent")
            ):
                raise RuntimeError("Invalid SENTINEL_CREDENTIALS configuration")
            if row["role"] in ("owner", "reviewer") and not row.get("owner_id"):
                raise RuntimeError("Owner scope required")
            if row["role"] == "agent" and not row.get("agent_ids"):
                raise RuntimeError("Agent scope required")
        return configured
    if os.environ.get("SENTINEL_ENV", "development") == "production":
        raise RuntimeError("Production requires scoped SENTINEL_CREDENTIALS")
    return [
        {
            "key": os.environ.get("SENTINEL_API_KEY") or DEV_DEFAULT_KEY,
            "subject": "local-admin",
            "role": "admin",
        }
    ]


def database_authority():
    backend = os.environ.get("SENTINEL_AUTH_BACKEND", "configured")
    if os.environ.get("SENTINEL_ENV") == "production" and backend != "database":
        raise RuntimeError("Production requires shared database credential authority")
    if backend not in ("configured", "database"):
        raise RuntimeError("Unknown SENTINEL_AUTH_BACKEND")
    return backend == "database"


def principal_from_row(row, *, now):
    if (
        not row
        or row.subject in RESERVED_SUBJECTS
        or not row.active
        or (row.expires_at and utc(row.expires_at) <= now)
    ):
        return None
    return Principal(
        row.subject, row.role, row.owner_id, tuple(row.agent_ids), row.version
    )


def _current_principal(db, row):
    # Permanent credentials need no clock read. For expiring credentials the
    # database clock must be sampled after any wait for the credential row.
    now = (
        processing_time(db) if row is not None and row.expires_at is not None else None
    )
    return principal_from_row(row, now=now)


# Read only the authority fields, without hydrating or reusing an ORM
# credential from a previous snapshot. Never project the credential hash.
_AUTHORITY = select(
    ServiceCredential.subject,
    ServiceCredential.role,
    ServiceCredential.owner_id,
    ServiceCredential.agent_ids,
    ServiceCredential.version,
    ServiceCredential.active,
    ServiceCredential.expires_at,
)
_CREDENTIAL_BY_KEY = _AUTHORITY.where(
    ServiceCredential.key_hash == bindparam("fingerprint")
)
_LOCKED_AUTHORITY = _AUTHORITY.where(
    ServiceCredential.subject == bindparam("actor")
).with_for_update(read=True)


def locked_authority(db, subject):
    """Share read access until commit. Credential changes still require exclusivity."""
    row = db.execute(_LOCKED_AUTHORITY, {"actor": subject}).one_or_none()
    return _current_principal(db, row)


def _authority_read(db):
    # Close standalone reads successfully. An implicit ROLLBACK on session
    # close clears psycopg 3's prepared statements on the pooled connection.
    # Never commit or close a caller-owned transaction.
    return SessionLocal.begin() if db is None else nullcontext(db)


def principal_for_subject(subject, db=None):
    if database_authority():
        with _authority_read(db) as session:
            row = session.get(ServiceCredential, subject)
            return _current_principal(session, row)
    item = next((r for r in credentials() if r["subject"] == subject), None)
    return (
        Principal(
            item["subject"],
            item["role"],
            item.get("owner_id", ""),
            tuple(item.get("agent_ids", [])),
        )
        if item
        else None
    )


def principal_for_fingerprint(fingerprint, db=None):
    if database_authority():
        with _authority_read(db) as session:
            row = session.execute(
                _CREDENTIAL_BY_KEY, {"fingerprint": fingerprint}
            ).one_or_none()
            return _current_principal(session, row)
    for item in credentials():
        if hmac.compare_digest(digest(item["key"]), fingerprint):
            return Principal(
                item["subject"],
                item["role"],
                item.get("owner_id", ""),
                tuple(item.get("agent_ids", [])),
            )
    return None


def authenticate(key):
    if not isinstance(key, str) or not key.isascii() or not 1 <= len(key) <= 512:
        raise HTTPException(401, "Missing or invalid credential")
    principal = principal_for_fingerprint(digest(key))
    if principal is None:
        raise HTTPException(401, "Missing or invalid credential")
    return principal


def validate_authority():
    if database_authority():
        with SessionLocal() as db:
            rows = (
                db.query(ServiceCredential).filter_by(role="admin", active=True).all()
            )
            now = processing_time(db)
            if not any(principal_from_row(row, now=now) for row in rows):
                raise RuntimeError(
                    "Bootstrap an active administrator credential before serving requests"
                )
    else:
        credentials()


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def require_api_key(request: Request):
    key = request.headers.get("X-API-Key", "")
    if key:
        principal = authenticate(key)
    else:
        token = request.cookies.get("sentinel_session", "")
        db = SessionLocal()
        try:
            session = db.get(BrowserSession, digest(token)) if token else None
            if not session or utc(session.expires_at) <= processing_time(db):
                raise HTTPException(401, "Sign in required")
            principal = principal_for_fingerprint(session.credential_hash, db=db)
            if principal is None:
                raise HTTPException(401, "Credential revoked")
        finally:
            db.close()
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("Origin")
            allowed = os.environ.get(
                "SENTINEL_ALLOWED_ORIGINS",
                "http://localhost:5173,http://127.0.0.1:5173",
            ).split(",")
            if origin not in allowed or request.headers.get("X-Sentinel-CSRF") != "1":
                raise HTTPException(403, "Invalid browser origin or CSRF header")
    request.state.principal = principal
    return principal


def require_agent(principal, agent_id, db):
    if not principal.permits_agent(agent_id, db):
        raise HTTPException(403, "Agent outside credential scope")


def assert_current_principal(principal, db):
    if not database_authority():
        return
    row = (
        db.query(ServiceCredential)
        .filter_by(subject=principal.subject)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if principal_from_row(row, now=processing_time(db)) != principal:
        raise HTTPException(
            401, "Credential was revoked or changed during the operation"
        )


def agent_policies(principal, db):
    """Legacy unbound workloads cannot acquire a managed team's agents."""
    from app.models.db import PolicyRecord

    query = db.query(PolicyRecord.agent_id).filter(
        PolicyRecord.agent_id.in_(principal.agent_ids)
    )
    if principal.owner_id:
        return query.filter(PolicyRecord.owner_human_id == principal.owner_id)
    return query.filter(~PolicyRecord.owner_human_id.startswith("orgteam:"))


def reader_session(request: Request):
    # Secured routers authenticate before resolving their endpoint dependencies.
    principal = getattr(request.state, "principal", None)
    if principal is None:
        raise HTTPException(401, "Sign in required")
    with SessionLocal(info={"reader": principal}) as db:
        yield db


def require_known_team(db, owner_id):
    from app.models.db import Team

    if owner_id.startswith("orgteam:") and db.get(Team, owner_id) is None:
        raise HTTPException(422, "Unknown team scope")
