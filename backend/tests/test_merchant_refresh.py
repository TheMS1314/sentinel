import json
from pathlib import Path
import sys

import httpx
import pytest

from app.ops import merchant_refresh as m
from app.ops.merchant_research import MEDIA, SOURCES

DEMO = Path(__file__).parents[1] / "examples" / "merchant-refresh.json"


def test_offline_changes(monkeypatch):
    monkeypatch.setattr(httpx, "Client", lambda **kw: pytest.fail("network"))
    data = m.read(DEMO)
    before = m.refresh("EXAMPLE.com.", fixture=data)
    assert before["searches_sent"] == 0
    assert before["entity_status"] == "unverified"
    assert len(before["new_urls"]) == 2
    data["media"]["results"] = data["regulatory"]["results"]
    after = m.refresh("example.com", fixture=data, previous=before)
    assert after["new_urls"] == []
    assert after["no_longer_returned"] == ["https://apnews.com/synthetic-report"]
    assert after["status"] == "manual_review"
    data["regulatory"]["results"] = []
    assert m.refresh("example.com", fixture=data, previous=after)["status"] == "unknown"


def test_incompatible_inputs_fail_before_network(monkeypatch):
    monkeypatch.setattr(httpx, "Client", lambda **kw: pytest.fail("network"))
    data = m.read(DEMO)
    old = m.refresh("example.com", fixture=data)
    for kwargs in (
        {},
        dict(live=True, fixture=data),
        dict(live=True, previous=old),
        dict(fixture={}),
        dict(fixture=data, previous={**old, "domain": "other.com"}),
    ):
        with pytest.raises(ValueError):
            m.refresh("example.com", **kwargs)


@pytest.mark.parametrize("failure", [0, 1, 2])
def test_live_contract(monkeypatch, capsys, failure):
    calls = []

    def handle(req):
        calls.append(json.loads(req.content))
        if len(calls) == failure:
            return httpx.Response(429, text="sensitive")
        return httpx.Response(200, json={"results": []})

    client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: client(transport=httpx.MockTransport(handle), **kw),
    )
    monkeypatch.setenv("EXA_API_KEY", "dummy")
    monkeypatch.setattr(sys, "argv", ["refresh", "example.com", "--live-two-searches"])
    if failure:
        with pytest.raises(SystemExit) as ex:
            m.main()
        assert ex.value.code == 1
        captured = capsys.readouterr()
        assert not captured.out and "sensitive" not in captured.err
    else:
        m.main()
        assert json.loads(capsys.readouterr().out)["searches_sent"] == 2
        assert calls[0]["query"] != calls[1]["query"]
    assert [c["includeDomains"] for c in calls] == [list(SOURCES), list(MEDIA)][
        : failure or 2
    ]
