"""Run one scheduled, owner-scoped enrichment pass against a private review store."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3

import httpx
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.models.db import MerchantIdentity, SessionLocal
from app.ops.merchant_refresh import read, refresh
from app.ops.merchant_research import public_domain


def resolve(owner, domain):
    """Bind only an unambiguous, active directory record. Never infer an article's subject."""
    with SessionLocal() as db:
        rows = db.execute(
            select(MerchantIdentity.merchant_id, MerchantIdentity.version)
            .where(
                MerchantIdentity.owner_id == owner,
                MerchantIdentity.active.is_(True),
                MerchantIdentity.domain == domain,
            )
            .limit(2)
        ).all()
    if len(rows) != 1:
        return None
    return tuple(rows[0])


def period(now):
    return f"{now:%Y-%m}-{min(4, (now.day - 1) // 7 + 1)}"


def monitor(store, owner, domains, *, live=False, fixture=None, limit=1):
    if live == (fixture is not None) or not owner.strip() or not 1 <= limit <= 100:
        raise ValueError("Invalid configuration")
    domains = list(dict.fromkeys(public_domain(d) for d in domains))
    if not domains or (fixture is not None and domains != [fixture.get("domain")]):
        raise ValueError("Invalid domains")
    origin = "exa" if live else "fixture"
    store.execute("""CREATE TABLE IF NOT EXISTS reviews (
        origin TEXT, owner TEXT, domain TEXT, slot TEXT, merchant TEXT, version INTEGER,
        status TEXT, report TEXT, PRIMARY KEY(origin,owner,domain,slot))""")
    slot = period(datetime.now(timezone.utc))
    reserved = 0
    for domain in domains:
        key = (origin, owner, domain)
        binding = resolve(owner, domain)
        if binding is None:
            yield dict(domain=domain, status="unresolved")
            continue
        existing = store.execute(
            "SELECT merchant,version,status FROM reviews WHERE origin=? AND owner=? AND domain=? AND slot=?",
            (*key, slot),
        ).fetchone()
        if existing:
            status = existing[2] if existing[:2] == binding else "identity_changed"
            yield dict(domain=domain, status=status, cached=True)
            continue
        if reserved >= limit:
            yield dict(domain=domain, status="deferred")
            continue
        with store:
            claimed = store.execute(
                "INSERT INTO reviews VALUES (?,?,?,?,?,?,'incomplete',NULL) ON CONFLICT DO NOTHING",
                (*key, slot, *binding),
            ).rowcount
        if not claimed:
            yield dict(domain=domain, status="concurrent")
            continue
        reserved += 1
        prior = store.execute(
            """SELECT report FROM reviews WHERE origin=? AND owner=? AND domain=?
            AND merchant=? AND version=? AND slot<? AND report IS NOT NULL
            ORDER BY slot DESC LIMIT 1""",
            (*key, *binding, slot),
        ).fetchone()
        report = None
        try:
            result = refresh(
                domain,
                live=live,
                fixture=fixture,
                previous=json.loads(prior[0]) if prior else None,
            )
            if resolve(owner, domain) != binding:
                status = "identity_changed"
            else:
                report = json.dumps(result)
                status = result["status"]
        except (ValueError, httpx.HTTPError, OSError, RecursionError):
            status = "failed"
        with store:
            store.execute(
                "UPDATE reviews SET status=?,report=? WHERE origin=? AND owner=? AND domain=? AND slot=?",
                (status, report, *key, slot),
            )
        yield dict(
            domain=domain,
            status=status,
            cached=False,
            new_leads=len(result["new_urls"]) if report else None,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("domains", nargs="+")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", type=Path)
    mode.add_argument(
        "--live-limit",
        type=int,
        choices=range(1, 101),
        metavar="N",
        help="Authorize up to 2*N billable searches",
    )
    args = parser.parse_args()
    previous_mask = os.umask(0o077)
    try:
        if str(args.store) == ":memory:":
            raise ValueError("Persistent store required")
        if args.live_limit and not os.getenv("EXA_API_KEY", "").strip():
            raise ValueError("Missing key")
        with closing(sqlite3.connect(args.store, timeout=10)) as store:
            failed = False
            for event in monitor(
                store,
                args.owner,
                args.domains,
                live=args.live_limit is not None,
                limit=args.live_limit or 1,
                fixture=read(args.fixture) if args.fixture else None,
            ):
                print(json.dumps(event), flush=True)
                failed |= event["status"] not in {
                    "manual_review",
                    "unknown",
                    "deferred",
                    "concurrent",
                }
            if failed:
                parser.exit(1, "One or more merchants require operator attention.\n")
    except (ValueError, OSError, sqlite3.Error, SQLAlchemyError, RecursionError):
        parser.exit(
            1, "Monitor unavailable. Check configuration, store and registry.\n"
        )
    finally:
        os.umask(previous_mask)


if __name__ == "__main__":
    main()
