"""Exercise an isolated Compose stack; never point this at an existing deployment.

CI starts a fresh Compose project. This script changes its demo database and
recreates/stops containers. It requires an explicit acceptance environment flag.
"""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
import base64
import json
import os
from pathlib import Path
import sys
import subprocess
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.schema_version import SCHEMA_REVISION
from app.loadtest.paced import measure, percentiles
from app.loadtest import http_authorization, wait_trace
from app.loadtest.http_connections import WorkerConnections
from app.loadtest.http_timings import summarize_responses

if os.environ.get("SENTINEL_ACCEPTANCE") != "1" or not os.environ.get(
    "COMPOSE_PROJECT_NAME", ""
).startswith("sentinel-ci-"):
    raise SystemExit(
        "Only run against a fresh sentinel-ci-* Compose project with SENTINEL_ACCEPTANCE=1"
    )
BASE = "http://127.0.0.1:8000"
registry = next(
    line.split("=", 1)[1]
    for line in (ROOT / "backend/.env").read_text().splitlines()
    if line.startswith("SENTINEL_CREDENTIALS=")
)
KEY = json.loads(registry)[0]["key"]
report = {
    "scope": "isolated Compose / PostgreSQL / SQL job queue / Redis quota / mock providers",
    "checks": {},
    "timings": {},
}


def compose(*args, input=None):
    return subprocess.run(
        ["docker", "compose", *args],
        cwd=ROOT,
        input=input,
        capture_output=True,
        check=True,
    ).stdout


def http(path, body=None, method=None, *, key=KEY, timing=None):
    if timing is not None:
        start = time.perf_counter()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={
            "X-API-Key": key,
            "Content-Type": "application/json",
            "Origin": "http://127.0.0.1:8000",
        },
    )
    if timing is not None and timing[3] is not None:
        status, trace, raw = timing[3].post(path, data, dict(req.header_items()))
    else:
        try:
            with urllib.request.urlopen(req, timeout=40) as response:
                status, trace, raw = (
                    response.status,
                    response.headers.get("X-Request-ID"),
                    response.read(),
                )
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()
    result = json.loads(raw) if raw.startswith((b"{", b"[")) else raw
    if timing is not None:
        elapsed = (time.perf_counter() - start) * 1000
        verdict = result.get("verdict") if isinstance(result, dict) else None
        stage, index, samples, _ = timing
        samples[stage, index] = (stage, trace, elapsed, verdict)
    return status, result


def wait_ready(timeout=120):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if http("/health")[0] == 200:
                return
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(1)
    raise AssertionError("Stack did not become ready")


def check(name, condition):
    if not condition:
        raise AssertionError(name)
    report["checks"][name] = "pass"
    print(name + ": pass", flush=True)


if sys.argv[1:] not in ([], ["--http-pilot"]):
    raise SystemExit("Usage: container_acceptance.py [--http-pilot]")
pilot = bool(sys.argv[1:])
if pilot and os.getenv("SENTINEL_PILOT_PAIRED") == "1" and __name__ == "__main__":
    raise SystemExit("Use scripts/http_pilot.py to launch the isolated scheduler")
if pilot and compose("port", "nginx", "8080").strip() != b"127.0.0.1:8000":
    raise SystemExit("Pilot requires this Compose project's loopback gateway")

wait_ready()
for replica in ("backend1", "backend2"):
    compose(
        "exec",
        "-T",
        replica,
        "python",
        "-c",
        "from app.core.razorpay_gateway import RazorpayGateway; raise SystemExit(0 if RazorpayGateway().mock_mode else 1)",
    )
check("built_frontend", http("/")[0] == 200)
agent = "ci_" + uuid.uuid4().hex
policy = {
    "agent_id": agent,
    "owner_human_id": "ci-owner",
    "authorized_goal": "buy weekly groceries",
    "max_amount_per_txn": 1000,
    "max_daily_total": 100000,
    "velocity_max_count": 1000,
    "time_window_start": 0,
    "time_window_end": 23,
}


def purchase(rid=None):
    return {
        "request_id": rid or "req_" + uuid.uuid4().hex,
        "agent_id": agent,
        "merchant_name": "AcceptanceShop",
        "merchant_category": "grocery",
        "amount": 1,
        "stated_intent": "buy weekly groceries",
    }


if pilot:
    existing = compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-XAt",
        "-U",
        "sentinel",
        "-d",
        "sentinel",
        "-c",
        "SELECT EXISTS(SELECT FROM transactions)",
    )
    if existing.strip() != b"f":
        raise SystemExit("HTTP pilot requires a fresh transaction database")
    destination = ROOT / "artifacts" / "http-pilot.json"
    destination.parent.mkdir(exist_ok=True)

    intervals = http_authorization.background_intervals(compose)
    affinity = http_authorization.replica_affinity(compose)
    if os.getenv("SENTINEL_PILOT_DISTINCT_CORES") == "1":
        from app.loadtest.placement import topology, replicas

        mapping = topology()
        first, second = replicas(mapping)
        if (
            affinity["allowed_cpus"] != {"backend1": [first], "backend2": [second]}
            or not affinity["pinned"]
        ):
            raise SystemExit("Expected separate API cores")
        affinity["topology"] = mapping
    database = {"before": http_authorization.database_profile(compose)}

    def checkpoint(data):
        data = dict(
            data,
            replica_affinity=affinity,
            database=database,
            background_intervals=intervals,
        )
        tmp = destination.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        tmp.replace(destination)

    checkpoint({"profile": "pilot", "status": "incomplete", "stages": {}})
    responses = {}
    traces = {}
    isolated = os.getenv("SENTINEL_PILOT_PAIRED") == "1"
    connections = (
        WorkerConnections() if os.getenv("SENTINEL_PILOT_KEEPALIVE") == "1" else None
    )
    driver_mask = None
    if isolated and os.getenv("SENTINEL_PILOT_DISTINCT_CORES") == "1":
        # Keep driver threads off the primary clock CPU. The spawned clock
        # sets its own masks, and the original topology is recorded above.
        driver_mask = os.sched_getaffinity(0)
        os.sched_setaffinity(
            0, driver_mask - {int(os.environ["SENTINEL_LOAD_CLOCK_CPU"])}
        )
        affinity["driver_cpus"] = sorted(os.sched_getaffinity(0))
    try:
        result = http_authorization.run(
            http,
            compose,
            wait_ready,
            policy,
            purchase,
            profile="pilot",
            checkpoint=checkpoint,
            timed_http=lambda label, index: partial(
                http, timing=(label, index, responses, connections)
            ),
            traces=traces,
            observer=partial(wait_trace.observe, ROOT)
            if os.getenv("SENTINEL_PILOT_TRACE") == "1"
            else None,
            isolated=isolated,
            warm_connection=connections.warm if connections else None,
            client_slots=int(os.getenv("SENTINEL_PILOT_CLIENT_SLOTS", "8")),
        )
    finally:
        if driver_mask is not None:
            os.sched_setaffinity(0, driver_mask)
        if connections:
            connections.close()
    if isolated:
        result["clock_cpus"] = [
            int(os.environ["SENTINEL_LOAD_CLOCK_CPU"]),
            int(os.environ["SENTINEL_LOAD_BACKUP_CPU"]),
        ]
    result["client"] = dict(
        keepalive=bool(connections), reused=connections.reused if connections else 0
    )
    # Keep log collection outside load, reconciliation and failure drills.
    try:
        lines = compose("logs", "--no-color", "--no-log-prefix", "backend1", "backend2")
    except subprocess.CalledProcessError:
        result["response_timings"] = {"status": "logs_unavailable"}
    else:
        result["response_timings"] = summarize_responses(
            responses.values(),
            lines.splitlines(),
            affected=[
                sample
                for (stage, index), sample in responses.items()
                if index in traces[stage].affected
            ],
        )
    database["after"] = http_authorization.database_profile(compose)
    checkpoint(result)
    check("http_pilot", http_authorization.meets_target(result))
    sys.exit(0)

check("policy_create", http("/api/policies", policy)[0] == 200)


def check_shadow():
    image = "sentinel-shadow-" + uuid.uuid4().hex
    backend = ROOT / "backend"
    subprocess.run(
        ["docker", "build", "-f", "Dockerfile.shadow", "-t", image, "."],
        cwd=backend,
        check=True,
        timeout=180,
    )
    try:
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--memory",
                "256m",
                "--pids-limit",
                "32",
                "--tmpfs",
                "/out:rw,noexec,nosuid,size=16m,uid=10001,gid=10001,mode=0700",
                "-v",
                f"{backend}/examples/shadow:/in:ro",
                image,
                "/in/events.csv",
                "/in/baseline.json",
                "/in/candidate.json",
                "/out/result.json",
                "--mode",
                "sequence",
            ],
            capture_output=True,
            check=True,
            timeout=30,
        )
        summary = json.loads(result.stdout)
        check("shadow_no_network", summary["advisory_only"] and summary["changed"] == 2)
    finally:
        subprocess.run(["docker", "image", "rm", image], check=True, timeout=30)
    status, saved = http("/api/policies/" + agent)
    check("shadow_policy", status == 200)
    header = (backend / "examples/shadow/events.csv").read_text().splitlines()[0]
    row = f"1,shadow1,{agent},2026-01-01T00:00:00Z,m1,AcceptanceShop,grocery,100,INR,buy weekly groceries,0,0,1440,CLEAR,APPROVE"
    status, result = http(
        "/api/shadow/replay",
        dict(
            agent_id=agent,
            policy_id=saved["policy_id"],
            version=saved["version"],
            transaction_minor=50,
            daily_minor=10000000,
            dataset=base64.b64encode((header + "\n" + row + "\n").encode()).decode(),
        ),
    )
    check(
        "shadow_dashboard_api",
        status == 200 and result["advisory_only"] and result["changed"] == 1,
    )


check_shadow()


req = purchase()
check("approve", http("/api/transactions/evaluate", req)[1]["verdict"] == "APPROVE")
check("replay", http("/api/transactions/evaluate", req)[1]["verdict"] == "APPROVE")
check(
    "changed_replay_conflicts",
    http("/api/transactions/evaluate", dict(req, amount=2))[0] == 409,
)
check(
    "hard_cap",
    http("/api/transactions/evaluate", dict(purchase(), amount=1001))[1]["verdict"]
    == "BLOCK",
)


# Merchant attributes are server-owned once a stable identity is supplied.
registered = http(
    "/api/merchants",
    {
        "owner_id": "ci-owner",
        "legal_name": "RegisteredCasino",
        "category": "casino",
        "domain": "casino.example",
        "operator_reference": "Synthetic CI operator registration",
        "expected_version": 0,
    },
)
check("merchant_directory_registration", registered[0] == 200)
spoofed = dict(
    purchase(),
    merchant_id=registered[1]["merchant_id"],
    merchant_name="Groceries",
    merchant_category="grocery",
)
check(
    "merchant_category_cannot_be_spoofed",
    http("/api/transactions/evaluate", spoofed)[1]["verdict"] == "BLOCK",
)


# Capture actual HTTP throughput scope and both success/failure counts.
def timed(_):
    start = time.perf_counter()
    status, _body = http("/api/transactions/evaluate", purchase())
    return status, (time.perf_counter() - start) * 1000


start = time.perf_counter()
with ThreadPoolExecutor(max_workers=8) as pool:
    results = list(pool.map(timed, range(24)))
elapsed = time.perf_counter() - start
latencies = sorted(t for _, t in results)
report["timings"]["http_mock"] = {
    "requests": len(results),
    "workers": 8,
    "successful": sum(s == 200 for s, _ in results),
    "failed": sum(s != 200 for s, _ in results),
    "elapsed_seconds": round(elapsed, 3),
    "throughput_per_second": round(len(results) / elapsed, 2),
    **percentiles(latencies),
}
check("http_concurrency", all(s == 200 for s, _ in results))

# Shared authority is independent of per-replica environment snapshots.
created = http(
    "/api/credentials",
    {
        "subject": "ci-agent",
        "action": "create",
        "expected_version": 0,
        "role": "agent",
        "agent_ids": [agent],
    },
)
check("shared_credential_issue", created[0] == 200)
agent_key = created[1]["credential"]


def scoped_me(key):
    req = urllib.request.Request(BASE + "/api/auth/me", headers={"X-API-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


check(
    "shared_credential_authentication",
    all(scoped_me(agent_key) == 200 for _ in range(4)),
)
check(
    "shared_credential_revoke",
    http(
        "/api/credentials",
        {"subject": "ci-agent", "action": "revoke", "expected_version": 1},
    )[0]
    == 200,
)
check(
    "revocation_reaches_all_replicas",
    all(scoped_me(agent_key) == 401 for _ in range(4)),
)

# Freeze at dispatch, then cancel the pending reservation before resuming.
state = http("/api/risk/overview")[1]
body = {
    "expected_version": state["guard"]["version"],
    "frozen": True,
    "reason": "CI freeze test",
}
check("freeze", http("/api/risk/guard", body)[0] == 200)
paused = purchase()
check(
    "frozen_approval",
    http("/api/transactions/evaluate", paused)[1]["verdict"] == "APPROVE",
)
check(
    "cancel_undispatched",
    http(
        "/api/payments/" + paused["request_id"] + "/cancel",
        {"reason": "CI cancel before unfreeze"},
    )[1]["status"]
    == "cancelled",
)
status, ledger = http("/api/finance/journal?request_id=" + paused["request_id"])
check(
    "ledger_release",
    status == 200 and [r["kind"] for r in ledger["items"]] == ["pending", "cancelled"],
)
status, position = http("/api/finance/payments/" + paused["request_id"])
check(
    "ledger_reconciled",
    status == 200 and not position["issues"] and not any(position["balances"].values()),
)
body.update(
    expected_version=body["expected_version"] + 1, frozen=False, reason="CI resume"
)
check("unfreeze", http("/api/risk/guard", body)[0] == 200)

# Accepted jobs live in PostgreSQL, so stopping Redis does not erase their work.
queued = http(
    "/api/transactions/evaluate-batch", {"requests": [purchase() for _ in range(12)]}
)
check("durable_batch_accepted", queued[0] == 200)
compose("stop", "redis")
try:
    check(
        "quota_outage_fails_closed",
        http("/api/transactions/evaluate", purchase())[0] == 503,
    )
    check("liveness_survives_quota_outage", http("/api/health/live")[0] == 200)
    check("readiness_reports_quota_outage", http("/health")[0] == 503)
finally:
    compose("start", "redis")
wait_ready()
for _ in range(100):
    status, batch = http("/api/jobs/batch/" + queued[1]["batch_id"])
    if status == 200 and batch["complete"]:
        break
    time.sleep(0.2)
check(
    "accepted_jobs_survive_redis_outage",
    status == 200 and batch["by_status"].get("DONE") == 12,
)

# Database interruption must fail closed while liveness remains available.
compose("stop", "postgres")
try:
    check(
        "database_outage_fails_closed",
        http("/api/transactions/evaluate", purchase())[0] == 503,
    )
    check("liveness_survives_database_outage", http("/api/health/live")[0] == 200)
    check("readiness_reports_database_outage", http("/health")[0] == 503)
finally:
    compose("start", "postgres")
wait_ready()
check(
    "database_restart_recovery",
    http("/api/transactions/evaluate", purchase())[0] == 200,
)

# Recreate one backend to change its container IP. Resolver must refresh and the
# surviving backend must continue serving requests without a gateway restart.
compose("stop", "backend1")
check("one_backend_down", http("/api/transactions/evaluate", purchase())[0] == 200)
compose("up", "-d", "--force-recreate", "backend1")
wait_ready()
seen = set()
for _ in range(40):
    status, data = http("/health")
    if status == 200:
        seen.add(data["instance_id"])
    if len(seen) == 2:
        break
    time.sleep(0.5)
check("backend_recreation_dns", seen == {"backend1", "backend2"})

# Capture a pending approval whose dispatch state could otherwise be rolled back.
guard = http("/api/risk/overview")[1]["guard"]
body.update(expected_version=guard["version"], frozen=True, reason="CI backup fixture")
assert http("/api/risk/guard", body)[0] == 200
restore_request = purchase()
assert http("/api/transactions/evaluate", restore_request)[1]["verdict"] == "APPROVE"
rid = restore_request["request_id"]
# Capture an independent reference before dumping. Keep row digests out of CI logs.
baseline = compose(
    "exec",
    "-T",
    "-e",
    "SENTINEL_DISPATCH_PAUSED=1",
    "backend1",
    "python",
    "-m",
    "app.ops.recovery",
    "baseline",
)
check("backup_inventory", json.loads(baseline)["review"]["pending"] >= 1)
start = time.perf_counter()
dump = compose(
    "exec", "-T", "postgres", "pg_dump", "-U", "sentinel", "-d", "sentinel", "-Fc"
)
# Release the source reservation before reopening the normal CI stack.
assert (
    http("/api/payments/" + rid + "/cancel", {"reason": "CI backup created"})[0] == 200
)
body.update(expected_version=guard["version"] + 1, frozen=False, reason="CI resume")
assert http("/api/risk/guard", body)[0] == 200

# Restore into a new throwaway database, never over the source.
compose("exec", "-T", "postgres", "createdb", "-U", "sentinel", "sentinel_restore_test")
try:
    compose(
        "exec",
        "-T",
        "postgres",
        "pg_restore",
        "-U",
        "sentinel",
        "-d",
        "sentinel_restore_test",
        "--no-owner",
        "--single-transaction",
        input=dump,
    )
    restored = (
        compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "sentinel",
            "-d",
            "sentinel_restore_test",
            "-Atc",
            "SELECT COUNT(*) FROM transactions",
        )
        .decode()
        .strip()
    )
    revision = (
        compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "sentinel",
            "-d",
            "sentinel_restore_test",
            "-Atc",
            "SELECT version_num FROM alembic_version",
        )
        .decode()
        .strip()
    )
    check(
        "backup_restore_records_and_schema",
        int(restored) > 20 and revision == SCHEMA_REVISION,
    )

    def verify_copy(expected_code):
        # Invoke the command in the backend image with the restored database URL.
        result = compose(
            "exec",
            "-T",
            "-e",
            "SENTINEL_DISPATCH_PAUSED=1",
            "backend1",
            "python",
            "-c",
            """import os,subprocess,sys
from sqlalchemy.engine import make_url
url=make_url(os.environ["SENTINEL_DATABASE_URL"])
os.environ["SENTINEL_DATABASE_URL"]=url.set(database="sentinel_restore_test").render_as_string(hide_password=False)
result=subprocess.run([sys.executable,"-m","app.ops.recovery","verify"])
if result.returncode!=int(sys.argv[1]):
    raise SystemExit("Unexpected recovery status")
""",
            str(expected_code),
            input=baseline,
        )
        return json.loads(result)

    audit = verify_copy(2)
    check(
        "restore_requires_pending_review",
        not audit["errors"] and audit["review"]["pending"] >= 1,
    )
    # Exercise the real runtime role against the restored snapshot. An open
    # database guard models a backup that predates an incident freeze.
    output = compose(
        "exec",
        "-T",
        "-e",
        "SENTINEL_DISPATCH_PAUSED=1",
        "backend1",
        "python",
        "-",
        rid,
        input=b"""import os
import sys
from sqlalchemy.engine import make_url

url = make_url(os.environ["SENTINEL_DATABASE_URL"])
os.environ["SENTINEL_DATABASE_URL"] = url.set(database="sentinel_restore_test").render_as_string(hide_password=False)

from app.core.orchestrator import SentinelOrchestrator
from app.models.db import DispatchClaim, DispatchGuard, PaymentRecord, SessionLocal

rid = sys.argv[1]
with SessionLocal() as db:
    guard = db.get(DispatchGuard, 1)
    guard.frozen = False
    db.commit()
    assert db.get(PaymentRecord, rid).state == "pending"
    assert db.get(DispatchClaim, rid) is None
    executor = SentinelOrchestrator(db)
    assert executor.gateway.mock_mode
    result = executor.dispatch_payment(rid)
    assert result["status"] == "guard_hold" and "deployment" in result["reason"]
with SessionLocal() as db:
    payment = db.get(PaymentRecord, rid)
    assert payment.state == "pending" and payment.order_id is None
    assert db.get(DispatchClaim, rid) is None
print("restored_dispatch_paused")
""",
    )
    check(
        "restored_pending_approval_cannot_dispatch_while_paused",
        output.strip() == b"restored_dispatch_paused",
    )
    # Damage only the disposable restore. A missing transfer must fail both checks.
    compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "sentinel",
        "-d",
        "sentinel_restore_test",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        """UPDATE dispatch_guard SET frozen=true WHERE id=1;
        DELETE FROM ledger_transfers WHERE id=(SELECT min(l.id) FROM ledger_transfers l
        JOIN payments p USING(request_id) WHERE p.state='pending')""",
    )
    damaged = verify_copy(1)
    check(
        "restore_detects_lost_transfer",
        damaged["errors"].get("inventory_mismatch") == 1
        and damaged["errors"].get("ledger_mismatch", 0) > 0,
    )
finally:
    compose(
        "exec", "-T", "postgres", "dropdb", "-U", "sentinel", "sentinel_restore_test"
    )
report["timings"]["logical_restore_seconds"] = round(time.perf_counter() - start, 3)
# The actual runtime principal is not the schema owner and cannot erase history.
privileges = compose(
    "exec",
    "-T",
    "backend1",
    "python",
    "-c",
    "from app.models.db import SessionLocal;from app.ops.db_privileges import validate;db=SessionLocal();validate(db);print('restricted');db.close()",
)
check(
    "restricted_runtime_database_authority", privileges.decode().strip() == "restricted"
)
# Verify actual signed HTTPS delivery across the container boundary.
case = http(
    "/api/ops/incidents",
    {"request_id": req["request_id"], "summary": "CI synthetic manual review"},
)
check("incident_create", case[0] == 200)
incident_id = case[1]["incident_id"]
end = time.monotonic() + 30
while time.monotonic() < end:
    delivered = [
        a
        for a in http("/api/ops/alerts")[1]
        if a["incident_id"] == incident_id and a["state"] == "delivered"
    ]
    if delivered:
        break
    time.sleep(1)
if not delivered:
    print(compose("logs", "--no-color", "--tail", "15", "alerts").decode(), flush=True)
    print("ALERT_DIAGNOSTICS", json.dumps(http("/api/ops/alerts")[1]), flush=True)
check("signed_https_alert_delivered", bool(delivered))
sink = compose(
    "exec",
    "-T",
    "alerts",
    "python",
    "-c",
    "import urllib.request,ssl;print(urllib.request.urlopen('https://alerts:8443/',context=ssl.create_default_context(cafile='/certs/server.crt')).read().decode())",
)
check("https_sink_received_unique_event", json.loads(sink)["unique_events"] > 0)
notification = http("/api/ops/alerts/check", {"check_id": str(uuid.uuid4())})
check("notification_check_queued_without_payment", notification[0] == 200)
alert_path = "/api/ops/alerts/" + notification[1]["event_id"]
end = time.monotonic() + 30
while time.monotonic() < end:
    state, alert = http(alert_path)
    if state == 200 and alert["state"] == "delivered":
        break
    time.sleep(1)
check(
    "notification_check_delivery_confirmed",
    state == 200 and alert["state"] == "delivered" and bool(alert["delivered_at"]),
)
for _ in range(30):
    code, summary = http("/api/ops/summary")
    scan = summary.get("finance_scan") if code == 200 else None
    if scan and scan["completed_at"] and scan["checked"] > 0:
        break
    time.sleep(1)
check(
    "automatic_finance_scan",
    scan and scan["checked"] > 0 and scan["completed_at"] and not scan["stalled"],
)
check("protected_operational_metrics", http("/api/ops/metrics")[0] == 200)
# The actual background worker persists a missing-credential result, never a
# fabricated clean rating. Two replicas share one leased binding and schedule.
merchant = http(
    "/api/merchants",
    dict(
        owner_id="ci-owner",
        legal_name="ScheduledShop",
        category="grocery",
        domain="scheduled.example",
        operator_reference="Synthetic scheduler acceptance",
        expected_version=0,
    ),
)
check("scheduled_provider_merchant", merchant[0] == 200)
mid = merchant[1]["merchant_id"]
bound = http(
    "/api/providers/bindings",
    dict(
        merchant_id=mid,
        provider="recorded_future",
        external_id="idn:scheduled.example",
        auto_refresh=True,
        refresh_interval_seconds=600,
        expected_version=0,
    ),
)
check("scheduled_provider_binding", bound[0] == 200)
bid = bound[1]["binding_id"]
end = time.monotonic() + 20
state = None
while time.monotonic() < end:
    state = next(
        (b for b in http("/api/providers")[1]["bindings"] if b["binding_id"] == bid),
        None,
    )
    if state and state["refresh_status"] == "not_configured":
        break
    time.sleep(1)
check(
    "scheduled_provider_missing_key_is_explicit",
    state is not None
    and state["refresh_status"] == "not_configured"
    and not state["refresh_in_progress"],
)
check(
    "scheduled_provider_absence_holds_payment",
    http("/api/transactions/evaluate", dict(purchase(), merchant_id=mid))[1]["verdict"]
    == "HOLD",
)
# Verify a single evidence append despite both workers polling the same binding.
count = compose(
    "exec",
    "-T",
    "backend1",
    "python",
    "-c",
    "import sys;from app.models.db import SessionLocal,ProviderEvidence;db=SessionLocal();print(db.query(ProviderEvidence).filter_by(binding_id=sys.argv[1]).count());db.close()",
    bid,
)
check("scheduled_provider_replica_claim_is_unique", int(count.decode().strip()) == 1)


def tenant_acceptance():
    owners = []
    for index in range(2):
        status, org = http("/api/organizations", {"name": f"Pilot {index}"})
        check(f"organization_{index}", status == 201)
        status, team = http(
            "/api/organizations/" + org["organization_id"] + "/teams",
            {"name": "Research"},
        )
        check(f"team_{index}", status == 201)
        scope = team["team_id"]
        status, issued = http(
            "/api/credentials",
            dict(
                subject=f"team-owner-{index}",
                action="create",
                expected_version=0,
                role="owner",
                owner_id=scope,
            ),
        )
        check(f"membership_{index}", status == 200)
        key = issued["credential"]
        owners.append(key)
        status, _ = http(
            "/api/policies",
            dict(policy, agent_id=f"team-agent-{index}", owner_human_id=scope),
            key=key,
        )
        check(f"team_policy_{index}", status == 200)
        budget_url = "/api/organizations/" + org["organization_id"] + "/budget"
        proposal = dict(
            expected_version=0,
            organization=10000,
            departments={"research": 8000},
            teams={
                scope: dict(
                    department="research",
                    limit=6000,
                    per_agent=5000,
                    approvals=dict(
                        review_from=100,
                        dual_from=100,
                        escalate_minutes=5,
                        expire_minutes=10,
                    ),
                )
            },
        )
        check(
            f"budget_owner_denied_{index}",
            http(budget_url, proposal, key=key)[0] == 403,
        )
        status, published = http(budget_url, proposal)
        check(f"budget_published_{index}", status == 200 and published["version"] == 1)
        check(f"budget_stale_version_{index}", http(budget_url, proposal)[0] == 409)
        status, blocked = http(
            "/api/transactions/evaluate",
            dict(purchase(), agent_id=f"team-agent-{index}", amount=51),
            key=key,
        )
        check(
            f"budget_agent_limit_{index}",
            status == 200
            and blocked["verdict"] == "BLOCK"
            and "budget_agent" in blocked["checked_rules"],
        )
        status, account = http(budget_url)
        check(
            f"budget_no_reservation_{index}",
            status == 200 and account["committed"]["organization"] == 0,
        )
        if index == 0:
            status, credential = http(
                "/api/credentials",
                dict(
                    subject="team-checker",
                    action="create",
                    expected_version=0,
                    role="reviewer",
                    owner_id=scope,
                ),
            )
            check("approval_checker", status == 200)
            order = dict(purchase(), agent_id="team-agent-0")
            status, held = http("/api/transactions/evaluate", order, key=key)
            check("approval_request", status == 200 and held["verdict"] == "HOLD")
            rid = order["request_id"]
            status, vote = http(
                "/api/holds/" + rid + "/resolve",
                dict(human_verdict="APPROVE", reason="Test invoice"),
                key=credential["credential"],
            )
            check(
                "approval_persisted",
                status == 200 and vote["status"] == "awaiting_second_approval",
            )
            path = "/api/ops/approval-events?request_id=" + rid
            check("approval_delivery_owner_denied", http(path, key=key)[0] == 403)
            end = time.monotonic() + 30
            while time.monotonic() < end:
                status, events = http(path)
                if status == 200 and events["counts"].get("delivered") == 2:
                    break
                time.sleep(1)
            check(
                "signed_approval_events",
                status == 200 and events["counts"].get("delivered") == 2,
            )
            status, _ = http(
                "/api/holds/" + rid + "/resolve",
                dict(human_verdict="BLOCK", reason="Close test hold"),
            )
            check(
                "approval_timers_cancelled",
                status == 200 and http(path)[1]["counts"].get("cancelled") == 2,
            )
    for index, key in enumerate(owners):
        status, visible = http("/api/organizations", key=key)
        check(
            f"organization_scope_{index}",
            status == 200 and [r["name"] for r in visible] == [f"Pilot {index}"],
        )
        status, visible = http("/api/policies", key=key)
        check(
            f"policy_scope_{index}",
            status == 200
            and [r["agent_id"] for r in visible] == [f"team-agent-{index}"],
        )
        check(
            f"team_denial_{index}",
            http(f"/api/policies/team-agent-{1 - index}/budget", key=key)[0] == 403,
        )


tenant_acceptance()


def paced_http(i):
    # Deterministic hard cap. No supplier, payment dispatch or shared-budget claim.
    status, result = http("/api/transactions/evaluate", dict(purchase(), amount=1001))
    if status in (429, 503):
        return "throttled" if status == 429 else "unavailable"
    if status == 200 and result.get("verdict") == "BLOCK":
        return "BLOCK"
    return "invalid"


for stage, rate, seconds in [("steady", 20, 2), ("burst", 100, 1)]:
    metrics = measure(paced_http, rate=rate, seconds=seconds)
    report["timings"]["http_hard_cap_" + stage] = metrics
    # Shared CI has no capacity SLA. Wrong decisions or unexpected failures fail CI.
    check(
        "paced_hard_cap_" + stage,
        metrics["decisions"] > 0
        and set(metrics["outcomes"]) <= {"BLOCK", "throttled", "unavailable"},
    )
report["timings"]["http_authorization"] = http_authorization.run(
    http, compose, wait_ready, policy, purchase
)
recovery = report["timings"]["http_authorization"]
check(
    "authenticated_http_recovery",
    recovery["reconciled_requests"] == 188
    and recovery["mock_orders"] == 152
    and all(stage["meets_target"] for stage in recovery["stages"].values()),
)
report["images"] = compose("images", "--format", "json").decode()
artifacts = ROOT / "artifacts"
artifacts.mkdir(exist_ok=True)
(artifacts / "container-acceptance.json").write_text(
    json.dumps(report, indent=2) + "\n"
)
print("ACCEPTANCE_TIMINGS " + json.dumps(report["timings"], sort_keys=True), flush=True)
print("COMPOSE_ACCEPTANCE_PASS", flush=True)
