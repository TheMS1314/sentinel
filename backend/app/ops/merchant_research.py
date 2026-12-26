"""Read-only Exa discovery for a human reviewer. Never called during dispatch."""

import argparse
from datetime import datetime, timezone
import json
import os
import re
from urllib.parse import urlsplit

import httpx

from app.core.intelligence_schemas import normalize_domain

SOURCES = ("www.ftc.gov", "www.fca.org.uk", "www.sec.gov", "www.rbi.org.in")
MEDIA = ("www.reuters.com", "apnews.com", "www.bbc.com")
CHANNELS = {
    "regulatory": (SOURCES, "consumer warning or enforcement notice"),
    "media": (MEDIA, "fraud allegations investigation or consumer complaints"),
}
LIMIT = 256 * 1024


def public_domain(value):
    domain = normalize_domain(value)
    suffix = domain.rsplit(".", 1)[1]
    if not re.fullmatch("[a-z]{2,63}", suffix) or suffix in {
        "localhost",
        "test",
        "local",
        "internal",
        "invalid",
        "example",
        "lan",
        "home",
        "arpa",
        "corp",
    }:
        raise ValueError("Supply a public merchant domain")
    return domain


def search(client, domain, key, *, channel="regulatory"):
    if not key or not key.isascii() or not key.isprintable() or not key.strip():
        raise ValueError("EXA_API_KEY required")
    sources, terms = CHANNELS[channel]
    body = {
        "query": f'"{public_domain(domain)}" {terms}',
        "type": "auto",
        "includeDomains": list(sources),
        "numResults": 10,
        "contents": {"highlights": True},
    }
    with client.stream(
        "POST",
        "https://api.exa.ai/search",
        json=body,
        headers={"x-api-key": key.strip(), "Accept-Encoding": "identity"},
        follow_redirects=False,
    ) as response:
        if response.status_code != 200:
            raise ValueError(f"Exa returned HTTP {response.status_code}")
        if response.headers.get("content-encoding", "identity") != "identity":
            raise ValueError("Unexpected encoding")
        raw = bytearray()
        for chunk in response.iter_bytes():
            if len(raw) + len(chunk) > LIMIT:
                raise ValueError("Oversized response")
            raw.extend(chunk)
        return json.loads(raw.decode("utf-8"))


def source_url(url, *, channel="regulatory"):
    if (
        not isinstance(url, str)
        or not re.fullmatch(r"[!-~]{1,2048}", url)
        or "\\" in url
    ):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.netloc in CHANNELS[channel][0]
        and parts.path.startswith("/")
        and not parts.path.startswith("//")
        and "?" not in url
        and "#" not in url
    )


def review(domain, payload, origin, *, channel="regulatory"):
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list) or len(results) > 10:
        raise ValueError("Unexpected results")
    # IDNA treats three additional characters as domain label separators.
    mentions = re.compile(
        r"(?<![\w.。．｡-])" + re.escape(domain) + r"(?![\w-]|[.。．｡]\w)", re.I
    )
    leads = {}
    for item in results:
        if not isinstance(item, dict):
            raise ValueError("Invalid result")
        url = item.get("url")
        if not source_url(url, channel=channel) or url in leads:
            continue
        highlights = item.get("highlights", [])
        if not isinstance(highlights, list):
            continue
        for snippet in [item.get("title"), *highlights]:
            if not isinstance(snippet, str):
                continue
            match = mentions.search(snippet)
            if match:
                leads[url] = snippet[max(0, match.start() - 100) : match.end() + 100]
                break
    return {
        "origin": origin,
        "domain": domain,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "status": "manual_review" if leads else "unknown",
        "results_received": len(results),
        "unverified_leads": [
            {"url": url, "excerpt": excerpt} for url, excerpt in leads.items()
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("domain", type=public_domain)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--live",
        action="store_true",
        help="Send one public domain to Exa. Charges may apply.",
    )
    mode.add_argument(
        "--fixture", type=argparse.FileType("rb"), help="Offline JSON fixture"
    )
    args = parser.parse_args()
    try:
        if args.live:
            with httpx.Client(timeout=10, trust_env=False) as client:
                data = search(client, args.domain, os.getenv("EXA_API_KEY"))
        else:
            with args.fixture as fixture:
                raw = fixture.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise ValueError("Oversized fixture")
            data = json.loads(raw.decode("utf-8"))
        report = review(args.domain, data, "exa" if args.live else "fixture")
    except (ValueError, httpx.HTTPError, OSError, RecursionError):
        parser.exit(
            1,
            "Research unavailable. Check input, credentials and provider status. Risk remains unknown.\n",
        )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
