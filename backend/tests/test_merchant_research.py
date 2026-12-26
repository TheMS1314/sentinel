import json
from pathlib import Path
import sys

import httpx
import pytest

from app.ops import merchant_research as research

FIXTURE = Path(__file__).parents[1] / "examples" / "merchant-research.json"


def test_demo(monkeypatch, capsys):
    monkeypatch.setattr(
        sys, "argv", ["research", "EXAMPLE.com.", "--fixture", str(FIXTURE)]
    )
    monkeypatch.setattr(httpx, "Client", lambda **kw: pytest.fail("offline"))
    research.main()
    report = json.loads(capsys.readouterr().out)
    assert report["origin"] == "fixture"
    assert report["status"] == "manual_review"
    assert report["results_received"] == 5
    assert [x["url"] for x in report["unverified_leads"]] == [
        "https://www.fca.org.uk/synthetic-demo"
    ]


@pytest.mark.parametrize(
    "domain",
    [
        "127.0.0.1",
        "root.local",
        "company.internal",
        "x.invalid",
        "https://example.com",
        "example.com:80",
        "x@foo.com",
        "foo.com/private",
        "a.123",
    ],
)
def test_invalid_domain(domain):
    with pytest.raises(ValueError):
        research.public_domain(domain)


@pytest.mark.parametrize(
    "url",
    [
        "http://www.ftc.gov/news",
        "https://www.ftc.gov@other.com/news",
        "https://www.ftc.gov:80/news",
        "https://www.ftc.gov//foo",
        "https://www.ftc.gov/news?redirect=other",
        "https://www.ftc.gov/\n",
        "https://[",
        "https://www.ftc.gov\\@evil.com/news",
    ],
)
def test_source_filter(url):
    assert not research.source_url(url)


@pytest.mark.parametrize(
    "text",
    [
        "store.example.com",
        "store。example.com",
        "example.com。au",
        "store．example.com",
        "example.com．au",
        "store｡example.com",
        "example.com｡au",
        "example.com.au",
        "example.com-foo",
        "example.com2",
        "example.commerce",
        "other.com",
    ],
)
def test_no_match_is_unknown(text):
    report = research.review(
        "example.com",
        {"results": [{"url": "https://www.ftc.gov/demo", "title": text}]},
        "fixture",
    )
    assert report["status"] == "unknown"
    assert report["unverified_leads"] == []


def test_request_contract():
    def handle(req):
        assert str(req.url) == "https://api.exa.ai/search"
        assert req.headers["x-api-key"] == "fake"
        data = json.loads(req.content)
        assert data["query"] == '"example.com" consumer warning or enforcement notice'
        assert set(data) == {
            "query",
            "type",
            "includeDomains",
            "numResults",
            "contents",
        }
        assert data["includeDomains"] == list(research.SOURCES)
        return httpx.Response(200, json={"results": []})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert research.search(client, "Example.com", "fake") == {"results": []}


@pytest.mark.parametrize(
    "status,body",
    [
        (302, b""),
        (429, b""),
        (500, b""),
        (200, b"bad"),
        (200, b" " * (research.LIMIT + 1)),
    ],
    ids=["redirect", "quota", "error", "malformed", "oversized"],
)
def test_failure_no_retry(status, body):
    calls = []

    def handle(req):
        calls.append(req.url)
        return httpx.Response(
            status, content=body, headers={"Location": "https://other.com"}
        )

    with (
        httpx.Client(
            transport=httpx.MockTransport(handle), follow_redirects=True
        ) as client,
        pytest.raises(ValueError),
    ):
        research.search(client, "example.com", "fake")
    assert len(calls) == 1


def test_missing_key(monkeypatch, capsys):
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["research", "example.com", "--live"])
    with pytest.raises(SystemExit) as error:
        research.main()
    assert error.value.code == 1
    assert "unknown" in capsys.readouterr().err
