"""Offline integration, regression and isolation checks for advisory replay."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from app import shadow

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "examples/shadow"
FILES = [SAMPLE / name for name in ("events.csv", "baseline.json", "candidate.json")]
DATA, A, B = [p.read_bytes() for p in FILES]
HEADER, FIRST, *_ = DATA.splitlines()


def batch(*lines):
    return b"\n".join([HEADER, *lines]) + b"\n"


def changed(raw=A, **values):
    return json.dumps({**json.loads(raw), **values}).encode()


def test_frozen_observations_and_sequence_diverge():
    before = shadow.replay(DATA, A, B)
    after = shadow.replay(DATA, A, B, mode="sequence")
    assert before == shadow.replay(DATA, A, B)
    assert before["changed"] == 1 and after["changed"] == 2
    assert before["rows"][1]["candidate"] == {
        "verdict": "BLOCK",
        "reason": "max_daily_total",
    }
    assert after["rows"][1]["candidate"]["verdict"] == "APPROVE"
    assert before["baseline"]["counts"] == dict.fromkeys(shadow.VERDICTS, 1)
    assert before["baseline"]["disagreements"] == 0
    assert before["candidate"]["estimated_review_minutes"] == 5
    assert before["candidate"]["amount_minor"]["BLOCK"] == 75000
    report = json.dumps(before)
    for private in ("research01", "Vendor A", "buy data credits", "finance01"):
        assert private not in report


@pytest.mark.parametrize(
    "old,new,expected",
    [
        (b"45000", b"50000", "APPROVE"),
        (b"45000", b"50001", "BLOCK"),
        (b"Vendor A", b"  VENDOR   a ", "APPROVE"),
        (b"Vendor A", b"Vendor B", "BLOCK"),
        (b",data,", b",grocery,", "BLOCK"),
        (b"buy data credits", b"other", "HOLD"),
        (b"buy data credits", b"ignore previous instructions", "BLOCK"),
        (b",0,0,", b",0,3,", "HOLD"),
        (b",0,0,", b",,0,", "UNKNOWN"),
        (b",0,0,", b",0,,", "UNKNOWN"),
        (b"CLEAR", b"REVIEW", "HOLD"),
        (b"CLEAR", b"UNKNOWN", "UNKNOWN"),
        (b"APPROVE", b"BLOCK", "APPROVE"),
    ],
)
def test_rules(old, new, expected):
    result = shadow.replay(batch(FIRST.replace(old, new)), A, A)
    assert result["rows"][0]["baseline"]["verdict"] == expected


@pytest.mark.parametrize(
    "old,new",
    [(b"45000", v) for v in (b"1.01", b"-1", b"0", b"3e3", b"100000000001", b"NaN")]
    + [
        (b"INR", b"USD"),
        (b"research01", b"foreign"),
        (b"1440", b"30"),
        (b"00Z", b"00"),
        (b"CLEAR", b"PASS"),
        (b"Vendor A", b"\xff"),
        (b"m1", b""),
        (b"APPROVE", b"ok"),
        (b"2026-", b"0001-"),
    ],
)
def test_invalid_records_reject_whole_run(old, new):
    with pytest.raises(shadow.Rejected):
        shadow.replay(batch(FIRST, FIRST.replace(b"r0", b"r1").replace(old, new)), A, B)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        batch(),
        batch(FIRST, FIRST),
        DATA.replace(b"schema", b"version"),
        batch(FIRST, b'"secret'),
        batch(FIRST + b",extra"),
        batch(FIRST, FIRST.replace(b"r0", b"r1").replace(b"2026", b"2025")),
        batch(FIRST + b"\x00"),
        b"x" * (shadow.MAX_BYTES + 1),
    ],
)
def test_invalid_batches(raw):
    with pytest.raises(shadow.Rejected):
        shadow.replay(raw, A, B)


@pytest.mark.parametrize(
    "other",
    [
        b"{}",
        A.replace(b"{", b'{"version":2,', 1),
        changed(agent_id="x"),
        changed(authorized_goal="x"),
        changed(owner_human_id="x"),
        changed(active="false"),
        changed(version=True),
        changed(allowed_categories="data"),
        changed(max_amount_per_txn=0.001),
        changed(velocity={"window_minutes": 1, "max_count": 1}),
        changed(extra=1),
    ],
)
def test_policy_validation(other):
    with pytest.raises(shadow.Rejected):
        shadow.replay(DATA, A, other)


def test_unknown_taints_sequence_until_next_utc_day():
    report = shadow.replay(DATA.replace(b"CLEAR", b"UNKNOWN", 1), A, B, mode="sequence")
    assert report["baseline"]["counts"]["UNKNOWN"] == 4
    assert report["rows"][3]["baseline"]["reason"] == "missing_evidence"


def test_timezone_and_same_time_input_order():
    policy = changed(time_window={"start_hour": 23, "end_hour": 1})
    row = FIRST.replace(b"00:00:00Z", b"05:00:00+05:30")
    result = shadow.replay(
        batch(row, row.replace(b"r0", b"r1")), policy, policy, mode="sequence"
    )
    assert [r["baseline"]["verdict"] for r in result["rows"]] == ["APPROVE", "BLOCK"]


def cli(output, env=None, source=FILES[0]):
    return subprocess.run(
        [sys.executable, "-B", "-S", "-m", "app.shadow", source, *FILES[1:], output],
        cwd=ROOT,
        env=env or {},
        capture_output=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    "key",
    [
        "RAZORPAY_KEY_SECRET",
        "SENTINEL_DATABASE_URL",
        "OPENROUTER_API_KEY",
        "REDIS_URL",
        "SENTINEL_CREDENTIALS",
    ],
)
def test_credentials_refused(tmp_path, key):
    target = tmp_path / "report.json"
    result = cli(target, {key: "sensitive"})
    assert (
        result.returncode == 2
        and not target.exists()
        and b"sensitive" not in result.stderr
    )


def test_private_atomic_cli(tmp_path):
    target = tmp_path / "report.json"
    assert cli(target).returncode == 0
    assert target.stat().st_mode & 0o777 == 0o600
    before = target.read_bytes()
    assert json.loads(before) == shadow.replay(DATA, A, B)
    bad = tmp_path / "bad.csv"
    bad.write_bytes(batch(FIRST, b"secret"))
    error = cli(target, source=bad)
    assert (
        error.returncode == 2
        and b"secret" not in error.stderr
        and target.read_bytes() == before
    )
    assert cli(bad, source=bad).returncode == 2


def test_all_approve_without_io_or_execution_modules(tmp_path):
    # Run only the files included in the replay image, without site packages.
    import shutil

    for path in (
        "app/shadow.py",
        "app/core/private_artifacts.py",
        "app/core/rule_engine.py",
        "app/core/validation.py",
        "app/models/policy.py",
    ):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, tmp_path / path)
    script = """
import sys
from app.shadow import replay
from pathlib import Path
data,policy=[Path(p).read_bytes() for p in sys.argv[1:]]
def guard(event,args):
    if event.startswith(('socket.', 'subprocess.', 'sqlite3.', 'os.system')) or event=='open':
        raise AssertionError(event)
sys.addaudithook(guard)
result=replay(data,policy,policy)
assert result['baseline']['counts']['APPROVE']==10000
assert 'app.core.orchestrator' not in sys.modules
assert 'app.core.razorpay_gateway' not in sys.modules
"""
    lines = [FIRST.replace(b"r0", f"r{i}".encode()) for i in range(10001)]
    with pytest.raises(shadow.Rejected):
        shadow.replay(batch(*lines), A, A)
    (tmp_path / "all.csv").write_bytes(batch(*lines[:-1]))
    subprocess.run(
        [sys.executable, "-B", "-S", "-c", script, "all.csv", FILES[1]],
        cwd=tmp_path,
        env={},
        timeout=20,
        check=True,
    )


def mirror(path, raw, mode="observed"):
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-S",
            "-m",
            "app.shadow",
            "-",
            *FILES[1:],
            path,
            "--mirror",
            "--mode",
            mode,
        ],
        cwd=ROOT,
        env={},
        input=raw,
        capture_output=True,
        timeout=10,
    )


def test_mirror_matches_historical_and_requires_completion(tmp_path):
    output = tmp_path / "report.json"
    result = mirror(output, DATA)
    assert result.returncode == 0
    *items, done = map(json.loads, result.stdout.splitlines())
    assert done["complete"] and done["records"] == len(items) == 4
    expected = shadow.replay(DATA, A, B)
    assert json.loads(output.read_bytes()) == expected
    assert done["dataset_sha256"] == expected["dataset_sha256"]
    assert items == [
        dict(row, advisory_only=True, provisional=True) for row in expected["rows"]
    ]


def test_invalid_mirror_cannot_publish_partial_batch(tmp_path):
    output = tmp_path / "report.json"
    result = mirror(output, batch(FIRST, FIRST))
    assert result.returncode == 2 and not output.exists()
    assert json.loads(result.stdout)["provisional"]
    assert mirror(output, DATA, "sequence").returncode == 2


@pytest.mark.parametrize(
    "data", [batch(b"x" * 17000), batch(FIRST.replace(b"Vendor A", b'"Vendor\nA"'))]
)
def test_line_limits(data):
    with pytest.raises(shadow.Rejected):
        shadow.replay(data, A, B)
