import json

import pytest

from app.loadtest.http_timings import summarize_responses


def log(trace, **fields):
    return json.dumps(
        dict(
            {
                "method": "POST",
                "path": "/transactions/evaluate",
                "status_code": 200,
                "request_id": trace,
                "duration_ms": 5,
                "instance_id": "backend1",
                "client_ip": "private-address",
            },
            **fields,
        )
    ).encode()


def test_join_before_percentiles_and_separate_paths():
    responses = [
        ("steady", "private-a", 50, "APPROVE"),
        ("steady", "private-b", 30, "APPROVE"),
        ("steady", "private-c", 14, "BLOCK"),
        ("burst", "private-d", 12, "APPROVE"),
    ]
    result = summarize_responses(
        responses,
        [
            log("private-d", instance_id="backend2"),
            log("private-b"),
            log("private-c"),
            log("private-a", duration_ms=48),
            log("unrelated"),
            b"not JSON",
            b"[]",
        ],
    )
    steady = result["steady"]
    assert steady["responses"] == steady["paired"] == 3
    approved = steady["replicas"]["backend1"]["APPROVE"]
    assert approved["count"] == 2
    assert approved["outside_server_timer"] == {"p50_ms": 2, "p95_ms": 25, "p99_ms": 25}
    assert approved["server_to_headers"]["p95_ms"] == 48
    assert steady["replicas"]["backend1"]["BLOCK"]["count"] == 1
    assert result["burst"]["replicas"]["backend2"]["APPROVE"]["count"] == 1
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize(
    "fields",
    [
        {"duration_ms": -1},
        {"duration_ms": float("nan")},
        {"duration_ms": True},
        {"duration_ms": "5"},
        {"instance_id": "private"},
        {"method": "GET"},
        {"path": "/health"},
        {"status_code": 503},
        {"request_id": []},
    ],
)
def test_reject_bad_samples_and_ambiguous_matches(fields):
    responses = [
        ("burst", k, 10, "BLOCK") for k in ["bad", "a", "a", "b", None, "missing"]
    ]
    result = summarize_responses(
        responses,
        [
            log("bad", **fields),
            log("a"),
            log("b"),
            log("b", instance_id="backend2"),
        ],
    )
    assert result == {"burst": {"paired": 0, "responses": 6, "replicas": {}}}
