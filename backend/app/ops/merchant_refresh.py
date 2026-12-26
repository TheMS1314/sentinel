"""Compare two Exa searches with a prior human-review snapshot for one domain."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path

import httpx

from app.ops.merchant_research import (
    CHANNELS,
    LIMIT,
    public_domain,
    review,
    search,
    source_url,
)


def read(path):
    with path.open("rb") as stream:
        data = stream.read(2 * LIMIT + 1)
    if len(data) > 2 * LIMIT:
        raise ValueError("Input too large")
    obj = json.loads(data.decode())
    if not isinstance(obj, dict):
        raise ValueError("Invalid input")
    return obj


def previous_urls(previous, domain, origin):
    if previous is None:
        return set()
    if (previous.get("domain"), previous.get("origin")) != (domain, origin):
        raise ValueError("Incompatible snapshot")
    channels = previous.get("channels")
    if not isinstance(channels, dict) or channels.keys() != CHANNELS.keys():
        raise ValueError("Incomplete snapshot")
    urls = set()
    for channel, leads in channels.items():
        if not isinstance(leads, list) or len(leads) > 10:
            raise ValueError("Invalid leads")
        for lead in leads:
            if not isinstance(lead, dict) or not source_url(
                lead.get("url"), channel=channel
            ):
                raise ValueError("Invalid source")
            urls.add(lead["url"])
    return urls


def refresh(domain, *, fixture=None, previous=None, live=False):
    if live == (fixture is not None):
        raise ValueError("Choose exactly one input mode")
    domain = public_domain(domain)
    origin = "fixture" if fixture is not None else "exa"
    known = previous_urls(previous, domain, origin)
    channels = {}

    def collect(channel, payload):
        result = review(domain, payload, origin, channel=channel)
        channels[channel] = result["unverified_leads"]

    if fixture is not None:
        if fixture.get("domain") != domain:
            raise ValueError("Fixture domain mismatch")
        for channel in CHANNELS:
            collect(channel, fixture.get(channel))
    else:
        with httpx.Client(timeout=10, trust_env=False) as client:
            for channel in CHANNELS:
                collect(
                    channel,
                    search(client, domain, os.getenv("EXA_API_KEY"), channel=channel),
                )
    current = {lead["url"] for leads in channels.values() for lead in leads}
    return dict(
        domain=domain,
        origin=origin,
        reviewed_at=datetime.now(timezone.utc).isoformat(),
        searches_sent=0 if fixture is not None else len(CHANNELS),
        status="manual_review" if current else "unknown",
        entity_status="unverified",
        channels=channels,
        new_urls=sorted(current - known),
        no_longer_returned=sorted(known - current),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("domain", type=public_domain)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", type=Path)
    mode.add_argument(
        "--live-two-searches",
        action="store_true",
        help="Authorize up to two billable searches",
    )
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    try:
        report = refresh(
            args.domain,
            live=args.live_two_searches,
            fixture=read(args.fixture) if args.fixture else None,
            previous=read(args.previous) if args.previous else None,
        )
    except (ValueError, OSError, httpx.HTTPError, RecursionError):
        parser.exit(
            1,
            "Refresh incomplete. Risk remains unknown. Retain the previous snapshot and check usage before retrying.\n",
        )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
