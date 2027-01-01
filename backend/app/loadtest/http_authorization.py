"""Mixed HTTP workload for the disposable Compose acceptance stack only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from hashlib import sha256
import json
import platform
import time
import uuid

from app.loadtest.paced import measure, SlotTrace

PROFILES = {
    "short": (("steady", 20, 5), ("burst", 40, 2)),
    "pilot": (("steady", 20, 1800), ("burst", 100, 60)),
}

EVALUATE = "/api/transactions/evaluate"

# Read the durable result independently of the HTTP response. Retain every
# journal line in order so duplicate entries cannot disappear in an aggregate.
SNAPSHOT = """
SELECT json_build_array(t.request_id,t.agent_id,t.submitted_by,d.verdict,
    p.state,p.amount_paise,p.order_id,c.amount_paise,
    (SELECT json_agg(json_build_array(l.kind,l.debit,l.credit,l.amount_paise)
                     ORDER BY l.id)
     FROM ledger_transfers l WHERE l.request_id=t.request_id))
FROM transactions t
LEFT JOIN decisions d USING(request_id)
LEFT JOIN payments p USING(request_id)
LEFT JOIN dispatch_claims c USING(request_id)
WHERE starts_with(t.request_id, :'prefix');
"""


def background_intervals(compose):
    probe = (
        "import json, os; print(json.dumps(["
        "int(os.getenv('SENTINEL_MONITOR_INTERVAL_SECONDS','30')), "
        "int(os.getenv('SENTINEL_PROVIDER_POLL_SECONDS','15'))]))"
    )
    return {
        replica: json.loads(compose("exec", "-T", replica, "python", "-c", probe))
        for replica in ("backend1", "backend2")
    }


def replica_affinity(compose):
    """Record the server process mask, not that of the docker exec probe."""
    probe = (
        "import json, os; print(json.dumps([os.getenv('SENTINEL_PILOT_CPU'), "
        "sorted(os.sched_getaffinity(1))]))"
    )
    masks = {}
    pinned = []
    for replica in ("backend1", "backend2"):
        requested, actual = json.loads(
            compose("exec", "-T", replica, "python", "-c", probe)
        )
        if requested is not None:
            if not requested.isdecimal() or actual != [int(requested)]:
                raise AssertionError(f"Unexpected CPU affinity for {replica}")
            pinned.append(int(requested))
        masks[replica] = actual
    if pinned and len(set(pinned)) != 2:
        raise AssertionError("Pin both replicas to distinct CPUs")
    return {"pinned": bool(pinned), "allowed_cpus": masks}


def snapshot(compose, prefix):
    data = compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-XAt",
        "-U",
        "sentinel",
        "-d",
        "sentinel",
        "-v",
        "ON_ERROR_STOP=1",
        "-v",
        "prefix=" + prefix,
        input=SNAPSHOT.encode(),
    )
    return [json.loads(line) for line in data.splitlines()]


def verify(rows, expected):
    """Require exact request, subject, decision, dispatch and journal parity."""
    if len(rows) != len(expected):
        raise AssertionError("Unexpected number of persisted HTTP requests")
    remaining = expected.copy()
    for rid, agent, subject, verdict, state, amount, order, claim, journal in rows:
        wanted = remaining.pop(rid, None)
        if wanted != (agent, subject, verdict, state):
            raise AssertionError("Unexpected identity, verdict or payment state")
        financial = (None, None, None, None)
        if state == "pending":
            financial = (100, None, None, [["pending", "reserved", "available", 100]])
        elif state == "mock":
            financial = (
                100,
                "mock_order_" + rid,
                100,
                [
                    ["pending", "reserved", "available", 100],
                    ["mock", "mock", "reserved", 100],
                ],
            )
        if (amount, order, claim, journal) != financial:
            raise AssertionError("HTTP payment, claim or journal mismatch")


def meets_target(report):
    """Capacity requires complete stages and all recovery evidence."""
    profile = PROFILES[report["profile"]]
    scheduled = sum(rate * seconds for _, rate, seconds in profile)
    return (
        all(
            report["stages"].get(name, {}).get("meets_target", False)
            for name, _, _ in profile
        )
        and report.get("reconciled_requests") == scheduled + 8
        and report.get("mock_orders") == scheduled * 4 // 5 + 8
        and report.get("redis_rejections") == report.get("recovered_orders") == 4
        and report.get("replays") == 8
    )


def run(
    http,
    compose,
    wait_ready,
    policy,
    purchase,
    *,
    profile="short",
    checkpoint=None,
    timed_http=None,
    traces=None,
    isolated=False,
    warm_connection=None,
    client_slots=8,
    observer=None,
):
    if (
        type(client_slots) is not int
        or client_slots not in (8, 24)
        or (profile != "pilot" and client_slots != 8)
    ):
        raise ValueError("Expected eight slots or the explicit 24-slot full pilot")
    stages = PROFILES[profile]
    if profile == "pilot":
        # Leave room for every arrival and recovery submission, even if
        # all are made within the policy's 24-hour velocity window.
        policy = dict(policy, velocity_max_count=100000)

    prefix = "bench_" + uuid.uuid4().hex[:16] + "_"
    agents = [prefix + str(i) for i in range(4)]
    keys = {}
    expected = {}
    report = {
        "run_id": uuid.uuid4().hex,
        "architecture": platform.machine(),
        "profile": profile,
        "agents": len(agents),
        "gateway": "mock",
        "stages": {},
        "status": "incomplete",
    }

    def require(status, result):
        if result[0] != status:
            raise AssertionError(f"Expected HTTP {status}, got {result[0]}")
        return result[1]

    for agent in agents:
        require(
            200,
            http(
                "/api/policies",
                dict(policy, agent_id=agent, owner_human_id="owner_" + agent),
            ),
        )
        issued = require(
            200,
            http(
                "/api/credentials",
                dict(
                    subject="actor_" + agent,
                    action="create",
                    expected_version=0,
                    role="agent",
                    agent_ids=[agent],
                ),
            ),
        )
        keys[agent] = issued["credential"]

    def request(agent, blocked=False, *, recovery=False):
        return dict(
            purchase(prefix + ("recovery_" if recovery else "") + uuid.uuid4().hex),
            agent_id=agent,
            merchant_name="Market " + agent,
            amount=1001 if blocked else 1,
        )

    def record(body, state="mock"):
        agent = body["agent_id"]
        blocked = body["amount"] > 1000
        expected[body["request_id"]] = (
            agent,
            "actor_" + agent,
            "BLOCK" if blocked else "APPROVE",
            None if blocked else state,
        )

    def submit(body, send=http):
        status, result = send(EVALUATE, body, key=keys[body["agent_id"]])
        if status in (429, 503):
            return "throttled" if status == 429 else "unavailable"
        if status != 200 or result.get("request_id") != body["request_id"]:
            return "invalid"
        wanted = "BLOCK" if body["amount"] > 1000 else "APPROVE"
        return wanted if result.get("verdict") == wanted else "invalid"

    def wave(bodies, outcome):
        with ThreadPoolExecutor(max_workers=4) as pool:
            if list(pool.map(submit, bodies)) != [outcome] * len(bodies):
                raise AssertionError("Unexpected concurrent recovery response")

    require(401, http(EVALUATE, request(agents[0]), key="invalid-fixture-key"))
    require(403, http(EVALUATE, request(agents[1]), key=keys[agents[0]]))
    verify(snapshot(compose, prefix), expected)
    for label, rate, seconds in stages:
        # Rotate the blocked request across agents every five arrivals.
        bodies = [request(agents[i % 4], i % 5 == 4) for i in range(rate * seconds)]
        # Keep only admitted IDs for reconciliation. The driver still
        # counts every scheduled index, including late and saturated drops.
        started = bytearray(len(bodies))

        trace = SlotTrace() if traces is not None else None

        def offer(index):
            started[index] = 1
            return submit(
                bodies[index], timed_http(label, index) if timed_http else http
            )

        monitor = observer if label == "burst" and trace else None
        with monitor() if monitor else nullcontext() as samples:
            metrics = measure(
                offer,
                rate=rate,
                seconds=seconds,
                workers=client_slots,
                trace=trace,
                isolated=isolated,
                warm_connection=warm_connection,
            )
        if monitor:
            from app.loadtest.wait_trace import summarize

            metrics["wait_trace"] = summarize(samples, trace.start, started, rate)
        if trace:
            if trace.held or trace.events != metrics["dropped_saturated"]:
                raise AssertionError("Slot trace disagrees with admission counts")
            traces[label] = trace
            metrics["saturation"] = trace.summary()
        report["stages"][label] = metrics
        print("HTTP_AUTHORIZATION", label, json.dumps(metrics), flush=True)
        if checkpoint:
            checkpoint(report)
        if sum(started) != metrics["started"]:
            raise AssertionError("HTTP admission count mismatch")
        for body, admitted in zip(bodies, started, strict=True):
            if admitted:
                record(body)
        if profile == "short":
            if not metrics["complete"]:
                raise AssertionError("Incomplete HTTP authorization stage")
            verify(snapshot(compose, prefix), expected)

    # Keep the database hot between pilot stages. Never count a failed
    # submission as a successful authorization, even if a write survived.
    if any(stage["failed"] for stage in report["stages"].values()):
        raise AssertionError("HTTP authorization response failure")
    if profile == "pilot":
        verify(snapshot(compose, prefix), expected)

    for agent in agents:
        bucket = "sentinel:rate:" + sha256(("actor_" + agent).encode()).hexdigest()
        count = compose("exec", "-T", "redis", "redis-cli", "ZCARD", bucket)
        if int(count) < 1:
            raise AssertionError("Missing agent Redis quota")

    # Reuse exactly the rejected IDs after recovery. No automatic retries in
    # timed stages. All outage checks and recovery durations are separate.
    recovery_prefix = prefix + "recovery_"

    def verify_recovery():
        verify(
            snapshot(compose, recovery_prefix),
            {
                rid: value
                for rid, value in expected.items()
                if rid.startswith(recovery_prefix)
            },
        )

    rejected = [request(agent, recovery=True) for agent in agents]
    compose("stop", "redis")
    try:
        wave(rejected, "unavailable")
        verify_recovery()
    finally:
        start = time.monotonic()
        compose("start", "redis")
    wait_ready()
    wave(rejected, "APPROVE")
    report["redis_restart_to_approvals_ms"] = round(
        (time.monotonic() - start) * 1000, 3
    )
    for body in rejected:
        record(body)
    verify_recovery()

    # Let the real outbox recover without a client resubmission.
    guard = require(200, http("/api/risk/overview"))["guard"]
    if guard["frozen"]:
        raise AssertionError("Expected fresh dispatch guard")

    def freeze(version, frozen):
        return require(
            200,
            http(
                "/api/risk/guard",
                dict(
                    expected_version=version,
                    frozen=frozen,
                    reason="HTTP benchmark dispatch drill",
                ),
            ),
        )

    held = [request(agent, recovery=True) for agent in agents]
    frozen = freeze(guard["version"], True)
    try:
        wave(held, "APPROVE")
        for body in held:
            record(body, "pending")
        verify_recovery()
    finally:
        start = time.monotonic()
        freeze(frozen["version"], False)
    ids = {body["request_id"] for body in held}
    while True:
        rows = snapshot(compose, recovery_prefix)
        if {row[0] for row in rows if row[4] == "mock"} >= ids:
            break
        if time.monotonic() - start > 30:
            raise AssertionError("Payment outbox did not recover")
        time.sleep(0.25)
    report["resume_to_mock_orders_ms"] = round((time.monotonic() - start) * 1000, 3)
    for body in held:
        record(body)
    verify_recovery()
    wave(held + rejected, "APPROVE")
    rows = snapshot(compose, prefix)
    verify(rows, expected)
    report.update(
        redis_rejections=len(rejected),
        recovered_orders=len(held),
        replays=len(held + rejected),
        reconciled_requests=len(rows),
        mock_orders=sum(row[4] == "mock" for row in rows),
    )
    report["status"] = "passed" if meets_target(report) else "missed_target"
    if checkpoint:
        checkpoint(report)
    return report


def database_profile(compose):
    """Snapshot cluster counters outside traffic on the disposable pilot server."""
    query = """
        SELECT json_build_object(
            'runtime_connections',(SELECT count(*) FROM pg_stat_activity
                WHERE datname=current_database() AND usename='sentinel_runtime'),
            'prepared_clients',(SELECT count(*) FROM pg_stat_activity
                WHERE datname=current_database() AND usename='sentinel_runtime'
                AND application_name='sentinel_prepared'),
            'socket_connections',(SELECT count(*) FROM pg_stat_activity
                WHERE datname=current_database() AND usename='sentinel_runtime'
                AND client_port=-1 AND client_addr IS NULL),
            'local_scram',(SELECT bool_and(auth_method='scram-sha-256')
                FROM pg_hba_file_rules WHERE type='local'),
            'latest_runtime_start',(SELECT max(backend_start) FROM pg_stat_activity
                WHERE datname=current_database() AND usename='sentinel_runtime'),
            'shared_buffers',current_setting('shared_buffers'),
            'wal_buffers',current_setting('wal_buffers'),
            'wal_compression',current_setting('wal_compression'),
            'fsync',current_setting('fsync'),
            'synchronous_commit',current_setting('synchronous_commit'),
            'full_page_writes',current_setting('full_page_writes'),
            'checkpoint_timeout',current_setting('checkpoint_timeout'),
            'checkpoint_completion_target',current_setting('checkpoint_completion_target'),
            'checkpoint_flush_after',current_setting('checkpoint_flush_after'),
            'checkpoints',(SELECT json_build_object(
                'timed',checkpoints_timed,'requested',checkpoints_req,
                'buffers',buffers_checkpoint,'write_ms',checkpoint_write_time,
                'sync_ms',checkpoint_sync_time,'stats_reset',stats_reset
            ) FROM pg_stat_bgwriter),
            'wal_segment_size',current_setting('wal_segment_size'),
            'wal_file',pg_walfile_name(pg_current_wal_insert_lsn()),
            'wal_sync_method',current_setting('wal_sync_method'),
            'track_wal_io_timing',current_setting('track_wal_io_timing'),
            'wal_write',wal_write,'wal_sync',wal_sync,
            'wal_write_time',wal_write_time,'wal_sync_time',wal_sync_time,
            'wal_bytes',wal_bytes,'wal_fpi',wal_fpi,
            'wal_buffers_full',wal_buffers_full,'stats_reset',stats_reset
        ) FROM pg_stat_wal
    """
    profile = json.loads(
        compose(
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
            query,
        )
    )
    if any(
        profile[k] != "on" for k in ("fsync", "synchronous_commit", "full_page_writes")
    ):
        raise AssertionError("HTTP pilot requires synchronous PostgreSQL durability")
    if profile.get("socket_connections") and (
        profile["socket_connections"] != profile["runtime_connections"]
        or profile["local_scram"] is not True
    ):
        raise AssertionError(
            "HTTP pilot requires exclusive SCRAM-authenticated socket connections"
        )
    return profile
