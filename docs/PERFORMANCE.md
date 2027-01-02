# Performance and shared-budget checks

Run these checks with synthetic data on a dedicated test machine. Record the commit, PostgreSQL version, CPU and memory limits, storage, database pool settings, worker count and competing workloads. Use the same settings for comparisons. Never point the tests at a shared installation. Test fixtures write data and leave synthetic reservations.

## PostgreSQL authorization

Use the backend development dependencies and an empty, disposable PostgreSQL database whose name ends in `_test`. Set `SENTINEL_TEST_DATABASE_URL` using test-only credentials. Run from the repository root. Without PostgreSQL the workload is skipped.

```sh
SENTINEL_PERFORMANCE_PROFILE=short python -m pytest -q -s backend/tests/test_performance.py::test_paced_shared_budget --timeout=180
```

| Profile | Steady at 20/s | Burst at 100/s | Scheduled | Shared limit, paise |
| --- | ---: | ---: | ---: | ---: |
| smoke (default) | 2 s | 1 s | 140 | 90 |
| short | 30 s | 5 s | 1,100 | 850 |
| endurance | 600 s | 5 s | 12,500 | 12,250 |
| pilot | 1,800 s | 60 s | 42,000 | 39,000 |

To check sustained scheduling beyond 8,409 arrivals, use `SENTINEL_PERFORMANCE_PROFILE=endurance` and `--timeout=900`. Check both stage reports for dropped arrivals and latency. Like short, this profile asserts accounting separately from capacity.

For the long rehearsal use `SENTINEL_PERFORMANCE_PROFILE=pilot` with `--timeout=2400`. Use a fresh database for each run. Avoid crossing UTC hour boundaries, which intentionally trigger clock checks. Reserve the full run for a machine that can first sustain the short profile.

Four synthetic agents in three teams share one organization. One-paise grocery requests make the organization cap bind halfway through the burst if every arrival is served. Test policies raise only their own velocity ceiling. The workload exercises actual authorization, organization locking, audit writes, reservation and ledger triggers. Dispatch is mocked. It excludes ingress, external providers, Redis, authentication middleware, semantic reasoning and capture history. A hard cap check is not evidence of provider throughput.

The test compares the approved IDs with the payment and transfer IDs, checks debit and credit accounts, amounts, persisted decision counts and budget consumption from both the underlying payments and daily exposure totals. Missed arrivals never consume capacity. If completed requests do not reach the limit, the timed run cannot establish behavior at exhaustion. The separate 100-attempt last-reservation test in test_budgets.py checks that race.

## Reading the two SENTINEL_LOAD lines

- The driver schedules arrivals independently of prior completions. It allows eight outstanding tasks (two for the PostgreSQL smoke profile on shared runners), drops arrivals when saturated or a full slot late, and never retries. Each stage drains before the next starts.
- Scheduled latency includes scheduling delay. Service latency starts at worker entry. Start lag includes all started requests. Latencies use nearest-rank p50, p95 and p99 in milliseconds for completed decisions. Read them alongside dropped and failed counts. Empty distributions have null percentiles.
- Decisions per second includes drain time and counts only valid APPROVE, HOLD and BLOCK decisions. Reported elapsed time is at least the offered window. Dropped means the generator never submitted the request. Failed includes exceptions, invalid responses and dependency or rate-limit rejections.
- The stage target requires every scheduled arrival to return a valid decision and scheduled p95 strictly below 250 ms. Both pilot stages must meet it. Short and smoke runs enforce accounting correctness and report missed targets without treating shared-runner speed as a release guarantee. Inspect the verdict mix to catch unexpected early exits.

## HTTP and dependency drills

The isolated Compose acceptance script preserves its 24-request concurrent HTTP sample and adds paced hard-cap checks at 20/s for two seconds and 100/s for one second. These use the local reverse proxy, application replicas, authentication and shared quotas. Every decision must be BLOCK. HTTP 429 and 503 are counted separately and prevent a passing performance result. Unexpected failures or no decisions fail the smoke check. See the http_hard_cap entries in the container acceptance artifact.

### Authenticated HTTP authorization and recovery

The containers job in `.github/workflows/sentinel-ci.yml` runs `python scripts/container_acceptance.py` on a fresh, disposable CI Compose stack. Follow that job's setup and teardown in a clean checkout. The script requires `SENTINEL_ACCEPTANCE=1` and a unique `sentinel-ci-*` project. It stops dependencies, changes dispatch controls and writes synthetic credentials and financial records. Both backends must use mock Razorpay. The CI overlay enables startup heap freezing on both replicas.

The mixed test uses four scoped agent credentials, separate owners and merchants, and eight client slots through Nginx. Invalid credentials must return 401 and cross-agent submissions 403 without writes. The test checks each subject's Redis quota bucket. One in five purchases exceeds the 1,000 INR limit. Other purchases cost 1 INR and exercise the normal dispatch path to the in-process mock.

| Stage | Offered | Duration | Approvals | Blocks |
| --- | ---: | ---: | ---: | ---: |
| Steady | 20/s | 5 s | 80 | 20 |
| Burst | 40/s | 2 s | 64 | 16 |

Each stage requires zero drops and failures, matching response IDs and verdicts, and scheduled p95 below 250 ms. This short test includes HTTP and database authorization costs. It excludes external gateway latency and settlement. It is separate from the 42,000-request internal pilot.

After timing, four concurrent submissions must return 503 with Redis stopped, leaving no records. After Redis restarts and readiness returns, the same IDs must authorize. A dispatch freeze then leaves four additional approvals pending with no claims. After resume, the outbox must dispatch within the polling window without client resubmission. Eight replays must preserve all orders. PostgreSQL checks cover all 188 unique requests, including 152 mock orders with one claim and the exact reservation and mock journal transitions per order. Blocks cannot have payment records, claims or transfers.

Read `timings.http_authorization` in the container-acceptance artifact. Recovery durations include Compose restart and readiness polling for Redis, or the resume call and database observation for the outbox. The timings exclude fault setup. The standard output also includes per-stage `HTTP_AUTHORIZATION` lines for incomplete runs.

### Full HTTP pilot

Run **HTTP authorization pilot** from the Actions tab to create a fresh Compose project and download the `http-pilot` artifact. Allow about 31 minutes for traffic plus build, reconciliation and recovery time. The manual workflow has a 50-minute limit. Normal pull request CI retains the short HTTP test.

The Compose gateway uses Nginx `least_conn` across its two API replicas. This favors the replica with fewer active connections when a payment takes longer than a block. Idle keepalive sockets do not count as active work. Kubernetes routes through a single Service address and does not use this Compose policy.

The full pilot joins timed HTTP responses to existing structured API logs after recovery. In `response_timings`, compare `paired` with `responses` for each stage before interpreting the distributions. Missing, malformed or ambiguous records reduce coverage. Unavailable logs do not change admission or financial checks. The report contains aggregates by replica and verdict, with no raw log lines or correlation IDs.

- `server_to_headers` measures API middleware entry through response start.
- `outside_server_timer` subtracts the server duration from **each** matching client duration before computing percentiles. It includes client serialization and decoding, transport, proxying, scheduling outside the middleware and body transfer. It cannot isolate network latency. Percentiles of these two distributions do not add up to end-to-end percentiles.

For a local run, start in a fresh disposable checkout with Python 3.12, Docker Compose, OpenSSL and port 8000 free. This procedure creates test credentials and removes the isolated project and volumes on exit. Discard the checkout after saving the JSON report.

```bash
(
  set -eu
  export COMPOSE_PROJECT_NAME="sentinel-ci-http-$(openssl rand -hex 8)"
  export COMPOSE_FILE=docker-compose.yml:docker-compose.ci.yml
  export SENTINEL_ACCEPTANCE=1
  python3 scripts/setup_dev.py
  echo 'SENTINEL_RATE_LIMIT_REQUESTS=5000' >> backend/.env
  mkdir -p artifacts/alert-certs
  openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=alerts' \
    -addext 'subjectAltName=DNS:alerts' -keyout artifacts/alert-certs/server.key \
    -out artifacts/alert-certs/server.crt
  trap 'docker compose down --volumes --remove-orphans' EXIT
  docker compose up -d --build
  python3 scripts/container_acceptance.py --http-pilot
)
```

The pilot requires a loopback gateway, mock payment mode on both replicas and an empty transactions table. It runs the mixed workload directly, without the other acceptance drills. Four synthetic agents use a velocity ceiling of 100,000 and the existing daily and per-purchase limits. Redis quotas remain enabled. Eight client slots include HTTP and response processing. Each stage drains before the next, with no reset of transaction or payment history.

| Stage | Rate | Duration | Scheduled | Expected approvals | Expected blocks |
| --- | ---: | ---: | ---: | ---: | ---: |
| Steady | 20/s | 30 minutes | 36,000 | 28,800 | 7,200 |
| Burst | 100/s | 60 seconds | 6,000 | 4,800 | 1,200 |

The driver writes `artifacts/http-pilot.json` at the start, after each stage and after reconciliation. It reports late arrivals, occupied slots, invalid or failed responses, scheduled and service latency, and recovery times. No retries count toward the timed results. Dropped arrivals still fail capacity, while verification continues for the requests actually submitted. A response error or reconciliation failure leaves the report incomplete. Only a successful exit with `status=passed` establishes a pass.

Both stages require zero drops, zero failures and scheduled p95 below 250 ms. The same Redis, outbox and replay drills add eight unique approvals outside the timed stages. Full success requires 42,008 reconciled requests and 33,608 mock orders. An internal PostgreSQL pilot result cannot establish HTTP capacity. This test uses local mock payments and excludes live network and settlement costs.

#### Isolated HTTP arrival clock

Select `paired_clock` in the workflow. Locally, replace the driver command with `SENTINEL_PILOT_PAIRED=1 python3 scripts/http_pilot.py`. The spawn-safe launcher requires at least two allowed Linux CPUs. It selects two distinct CPUs, preferring the highest IDs outside 0 and 2. The final report lists them in `clock_cpus`. Combine with `SENTINEL_PILOT_KEEPALIVE=1` and the optional replica affinity overlay to evaluate transport and placement together.

A dedicated process runs two timer threads. The backup wakes 1 ms after the scheduled time. A single ordered claim admits or drops each arrival exactly once. The deadline stays one tick after its original due time. The same eight slots cover pipe delivery, executor queueing and HTTP work. Shared state distinguishes reserved slots waiting to start from running workers. A delayed parent can still saturate the pilot even when the clock is on time. Check start lag, saturation and scheduled response latency alongside `max_clock_lag_ms` and `backup_claims`. Normal CI and the default manual pilot retain the in-process clock.

The synchronous evaluation endpoint opens and closes its session in its worker. PostgreSQL reads the trusted timestamp alongside policy and replay state after acquiring the agent lock. Empty SQL job queues share one 250 ms poll per replica. Committed local enqueues wake that poll early. Other replicas and expired leases remain discoverable through polling, and active jobs still use independent leased claims.

### Inspecting full driver slots

The full HTTP pilot records the requests holding the eight client slots when a new arrival cannot reserve one. A late wakeup counts as late even if every slot is occupied. The admission rule, schedule and target stay the same.

- Stage `saturation.events` counts failed reservations. `longest_run` counts consecutive saturated arrivals. `oldest_slot_age` summarizes the oldest reservation age in milliseconds at each event.
- Each event observes eight slots. `queued_observations` counts slots still awaiting worker start across all events. A slow request can appear repeatedly. `unique_requests` counts each affected admission once per stage.
- `response_timings → stage → during_saturation` repeats the timing breakdown for those distinct requests only. Compare paired coverage with unique admissions before interpreting differences. These are whole-request measurements selected by overlap, biased toward longer requests. They cannot establish which phase was active at the instant of a drop.

For a transport comparison, select `keepalive` in the workflow or set `SENTINEL_PILOT_KEEPALIVE=1` for the driver. This reuses a loopback HTTP/1.1 connection per timed worker and retires idle connections after five seconds. Requests still carry individual credentials. A socket error fails the submission without retry. The default opens fresh connections. `client.reused` counts attempts on already open sockets. Keep placement and database options fixed for comparisons.

### Optional replica CPU affinity

Select `pin_replicas` in the manual workflow to start backend1 on logical CPU 0 and backend2 on CPU 2. The default leaves both replicas under normal scheduling. For a local Linux run, insert these lines after setting `COMPOSE_FILE` in the fresh-stack procedure above, before starting Compose.

```bash
export COMPOSE_FILE="$COMPOSE_FILE:docker-compose.http-affinity.yml"
export SENTINEL_PILOT_CPU_1=0 SENTINEL_PILOT_CPU_2=2
```

Choose distinct logical CPU IDs allowed inside the containers. The overlay uses `taskset` before Python starts so server threads inherit the mask. Unavailable CPUs can prevent startup. Before traffic, the pilot reads each server process's allowed CPUs from inside its container and rejects mismatched, duplicate or partial assignments. Each checkpoint includes this initial snapshot under `replica_affinity`.

Affinity does not reserve cores. PostgreSQL, Redis, Nginx, the load driver and other host processes can still compete for them. Compare multiple runs on the same host with fresh volumes, identical arrival schedules and the same quota. The eight client slots and capacity thresholds apply in both modes.

### Optional PostgreSQL buffer experiment

Select `buffer_wal` in the manual workflow or append `:docker-compose.http-wal.yml` to `COMPOSE_FILE` before starting the disposable stack. The overlay uses 256 MiB of shared buffers, 32 MiB of WAL buffers and LZ4 compression of full-page images. Use a PostgreSQL build with LZ4 support and allow extra memory. This is a combined profile. Compare it to the default on similar hardware without changing CPU placement or load.

The full pilot records server settings and cluster-wide `pg_stat_wal` counters under `database.before` and `database.after`. Compare counters only when `stats_reset` matches. The interval includes setup requests, recovery and background jobs. A rising `wal_buffers_full` counts writes triggered by full WAL buffers. It does not establish the cause of an HTTP drop. The pilot checks that the database session reports `fsync`, `synchronous_commit` and `full_page_writes` enabled before and after the run.

### Payment timing breakdown

The disposable Compose CI overlay sets `SENTINEL_PROFILE_PAYMENTS=1`. Other deployments leave it off by default. The evaluation endpoint adds cumulative milliseconds to the existing structured access log, with no new request or payment attributes. The full HTTP report aggregates allowlisted entries in `response_timings → stage → replicas → replica → verdict → payment_ms`. Compare each phase's count to the paired response count. Missing phases are absent, never treated as zero.

| Timer | Includes |
| --- | --- |
| authorization | Locked evaluation including reservation and commit. A second pass after semantic review adds to the same timer. |
| agent_lock | Acquisition call for the per-agent advisory lock |
| authorization_commit | Authorization session commit |
| dispatch | Entire synchronous dispatch, including the payment gateway |
| claim | Emergency controls, authority checks, durable payment claim and commit |
| guard_lock | Shared advisory lock for dispatch controls |
| claim_lock | Guard lookup plus acquisition of the request or capped global claim lock |
| claim_commit | Commit before external I/O |
| gateway | Payment adapter call, using a mock in CI |
| record_result | Conditional write of the gateway outcome |
| result_commit | Commit after recording the outcome |

Timers overlap. Do not sum their percentiles. Commit durations include session work, and lock durations include client scheduling, database round trips and any connection checkout. To confirm database blocking, correlate a slow interval with PostgreSQL wait events and blocking sessions. Clock lag and occupied driver slots remain separate in the stage report.

### Other dependency drills

The same stack checks Redis and PostgreSQL outage behavior, readiness, liveness and recovery separately. It does not inject failures during the timed burst. Before claiming capacity, repeat full-duration tests through the deployed HTTP path with representative histories, monitor pool and lock waits, test recovery under traffic and compare repeated runs on agreed hardware. Keep the existing SQLite pipeline benchmark separate.

## Diagnosing missed arrivals

`mean_busy_workers` measures how many driver workers were executing submissions on average. It sums service time across all started attempts, including failures, and divides by the longer of the scheduled interval and elapsed time through drain. It excludes queueing, scheduling delays and dropped arrivals. For HTTP, this includes network time and response processing. It does not measure backend thread utilization. Brief periods with every slot occupied can still cause saturation drops even when the average is low.

The driver counts arrivals at least one interval late as `dropped_late`. For arrivals still within the interval, a full worker pool increments `dropped_saturated`. The sum equals `dropped`. The first drop records its zero-based index and scheduler lag in milliseconds. Neither category counts as a decision. Completed tasks are periodically reduced to measurement tuples so the driver does not retain thousands of completed futures and their locks.

For an early pilot check set `SENTINEL_STOP_ON_DROP=1` with the pilot profile. The first missed arrival fails the test after outstanding tasks drain. This incomplete run produces no accounting or capacity verdict for the interrupted stage. Leave the variable unset for full distributions and post-run ledger checks. Both modes retain the same arrival deadlines and pass criteria.

The PostgreSQL harness collects setup garbage once before starting the first clock and keeps automatic garbage collection enabled in both timed stages. A no-op dispatch method substitutes for the external gateway without allocating a mock call history per request. Deterministic requests use the same orchestrator as production. It now initializes semantic retrieval and reasoning on first use. The synthetic profile does not establish semantic or provider latency.


## Isolated PostgreSQL load clock

The PostgreSQL workload spawns a dedicated process for each stage. Its monotonic clock schedules arrivals independently of Python garbage collection and interpreter contention in the authorization process. The child receives only timing parameters, a pipe and the semaphore. It never receives a database connection, policy or callable. Worker threads still run in the parent. The HTTP driver retains the in-process clock.

An arrival reserves one of the same bounded worker slots before crossing the pipe. A worker releases it only after the operation ends. Pipe delay and time waiting for the parent count toward start lag and scheduled latency. The driver cannot build an unbounded queue or count a late arrival as a success. Reports expose the clock choice in `isolated_clock`. A host scheduling pause can still cause late drops, and busy workers can still cause saturation. Inspect both counters and all latency distributions.

## Optional dedicated process settings

For a long-lived CPython worker, `SENTINEL_FREEZE_STARTUP_HEAP=1` in `python -m app.server` collects and freezes the imported object graph before serving. The PostgreSQL test fixture offers the same setting before creating its workload. Automatic garbage collection remains active for new objects, including all requests. Objects in the frozen graph can retain cycles until shutdown. Use this only for dedicated processes, monitor memory and restart without the option to revert. The default is off.

On Linux, set `SENTINEL_LOAD_CLOCK_CPU` to a CPU number available to the isolated PostgreSQL load clock. Reserve that logical CPU separately from the database and worker pool. A single timer pins itself there and polls for the last 0.5 ms of each interval. This bounds active polling to about 5% of one core at 100/s. It never submits before the due time and keeps the same late-drop threshold. With the variable unset the driver sleeps normally. Neither option increases the eight-worker limit or changes the offer rate. Record the CPU allocation and settings when comparing runs.

Set `SENTINEL_LOAD_BACKUP_CPU` to a different available Linux CPU to run a second timer thread inside the isolated clock process. With paired timers both sleep to release the interpreter lock. The primary wakes at the due time and the backup wakes 1 ms later. The report records how many indices the backup claimed (including any drops) in `backup_claims` and the largest clock delay in `max_clock_lag_ms`. A lock protects one shared arrival index, slot check and pipe. The first timer to claim an index checks the original deadline and advances the index even on a drop. The other timer cannot resubmit it. A machine-wide pause can still cause a miss.

With `SENTINEL_LOAD_WARM_POOL=1`, the PostgreSQL test starts all worker threads and checks out one connection per thread before each timed stage. All connections return to the pool before the clock starts. No authorization or transaction history is generated by warmup. The pool needs capacity for all workers. These results measure warm capacity and exclude cold connection setup. Leave this option unset to include on-demand startup.

For example, on a host with CPUs 0–4 and a disposable PostgreSQL instance assigned to CPU 1, use the following after setting the test URL. Run the short profile first.

```sh
SENTINEL_PERFORMANCE_PROFILE=pilot SENTINEL_FREEZE_STARTUP_HEAP=1 \
SENTINEL_LOAD_CLOCK_CPU=3 SENTINEL_LOAD_BACKUP_CPU=4 SENTINEL_LOAD_WARM_POOL=1 taskset -c 2 python -m pytest -qs \
  backend/tests/test_performance.py::test_paced_shared_budget --timeout=2400
```

The **Authorization capacity pilot** workflow runs on manual dispatch or when an in-repository pull request includes `[run-pilot]` in its description at opening or synchronization. It requires a four-CPU Linux runner with PostgreSQL 16. It creates a fresh socket-only database, applies migrations, runs with startup freezing and pool warmup enabled, and assigns CPUs 0–1 to PostgreSQL and authorization, CPU 3 to the primary timer and CPU 2 to its backup. Read the stage lines in the job summary and the accounting assertions in the test log. A manual dispatch near the beginning of a UTC hour avoids crossing the hour boundary.

## Behavioral history lookup

The risk scorer reads the most recent 200 qualifying purchases for the current agent at or before the request timestamp. It runs while authorization holds the agent lock. Looking up the payment for every historical candidate can consume hundreds of index and heap accesses, even when only 200 observations are returned.

PostgreSQL revision `0017_risk_observations` maintains a row for each transaction whose payment state is `created`, `mock` or `captured`. The row holds the transaction ID, agent ID, UTC timestamp, hour, amount, merchant name and category. It contains no intent, model payload, reviewer data or payment reference. Treat the table as sensitive financial data. Storage grows with qualifying transactions. Indexing by agent, timestamp and transaction ID supports a backward scan that can stop after 200 rows. Older observations remain available for historical cutoffs and for transitions that remove a more recent purchase.

- A PostgreSQL trigger updates membership inside the same transaction as the payment write. A rollback also rolls back the observation. Moving between qualifying states preserves one row. Runtime transaction records are immutable.
- The service uses the projection for behavioral scoring only. Owner and agent sessions, plain SQLAlchemy sessions and SQLite read the original transaction/payment join. Full audit and replay reads retain the source records. Neither spending limits nor dispatch authority depend on the observation table.
- Tied request timestamps use the larger transaction ID first on both paths. Earlier versions left that tie unspecified, so the selected 200 can change for a tie at the cutoff. The timestamp filter remains inclusive.
- To exercise source parity, run `python -m pytest backend/tests/test_risk_observations.py backend/tests/test_migrations.py backend/tests/test_db_privileges.py` with a dedicated PostgreSQL test database. The suite checks historical cutoffs, ties, mixed payment states, other agents, rollbacks, restricted access, rebuilds and recovery drift. Synthetic checks do not establish production capacity.

### Checking the restricted query plan

Use the non-owner runtime role on a disposable dataset with accumulated history and up-to-date statistics. The row-security predicate reads the session scope once for each statement execution. An identical predicate expressed as a per-row comparison can cause PostgreSQL to underestimate the visible population, scan the agent’s history and sort all matches. A schema-owner test can hide this effect because the owner may bypass row security. The migration test exercises a reused prepared statement under multiple scopes and checks that the indexed scan stops at 200 rows.

If a test deployment ran an earlier draft of revision 0017 from this pull request, recreate the disposable database from the merged migrations. Upgrading an existing preview schema already stamped 0018 does not reinstall the revised policy.

### Monitoring open holds

The operations monitor and review dashboard count decisions where the original verdict is HOLD and no override exists. PostgreSQL revision `0018_review_backlog` adds a partial index on request ID for just those rows. PostgreSQL automatically adds new holds and removes them on resolution. All row security and alert thresholds still apply. A large unresolved queue can still make the count expensive.

### Deploying revisions 0017 and 0018

1. Drain API and background writers, take a verified backup and measure the available storage. The PostgreSQL migration holds a payment write lock while it backfills from the complete ledger and installs the trigger. Rehearse the migration with a representative restored database. Allow for the new table, its two indexes, the partial index on decisions, WAL and backup growth. Index creation also takes a write lock on decisions.
2. Upgrade Alembic through `0021_exposure_scope` using the schema owner. Reapply restricted runtime grants and deploy matching API and worker builds. SQLite advances the revision without adding the PostgreSQL table.
3. Run the [paused recovery check](RECOVERY.md). Resolve any `risk_history_mismatch` finding. Confirm startup validates the enabled trigger, row security and read-only runtime grants. Resume traffic only after reconciliation and rollout approval.
4. For rollback, stop all writers first. Use the reviewed backup and recovery process. A schema downgrade to `0016_payment_exposure` removes the partial index, the projection and its maintenance objects. Pair that revision with the matching prior application and grants. Never run mixed writer versions.

For a controlled comparison, use fresh databases, the same eight driver workers, pinned replica placement and identical payment mocks. Compare scheduled p95, late and saturated drops, failed responses and recovery separately. PostgreSQL operators can inspect execution plans with `EXPLAIN (ANALYZE, BUFFERS)` on a disposable clone. Measure the new trigger's payment write cost alongside read savings. A faster lookup alone cannot establish a zero-drop HTTP result.

### PostgreSQL pool warmup

Select `warm_pool` or append `docker-compose.http-pool.yml` to the pilot Compose files. This profile reserves ten connections per replica during startup and probes each with `SELECT 1`. It sets `SENTINEL_DB_WARM_CONNECTIONS=10` (default 0, bounded by the configured pool size) and `SENTINEL_DB_RECYCLE_SECONDS=0` (default 300, zero disables age-based recycling). Checkout health checks remain enabled. An unavailable connection can still require replacement. Budget for all replica pools, overflow, migrations, and administrative connections before enabling this profile.

Compare `database.before` and `database.after` for the runtime role's session count and newest session start time. A newer start indicates at least one new session still present at sampling time. These snapshots cannot count short-lived reconnects or establish that a particular request waited on a connection.

### Authorization and dispatch round trips

For a provisional approval with prior payment history, PostgreSQL service sessions append the attempt and read the latest 200 eligible behavioral observations in one statement under the agent lock. The modifying CTE runs once even when the history query is empty. A later failure rolls back the append with the decision. Replays bypass the append. Blocks skip the history query. Sessions outside the service projection retain the separate, scoped history lookup.

Registered merchant checks take shared row locks during evaluation and dispatch. Independent readers can proceed while edits still wait. After the dispatch guard and claim locks, PostgreSQL reads the database clock with the payment context. The conditional pending-to-processing update checks expiration again after authority and merchant checks. A missed deadline creates no claim or gateway call. The claim still commits before external I/O.

For comparison with PR #54, enable all five HTTP pilot options. Inspect scheduled latency and saturation alongside authorization, dispatch, claim and commit timings. The synthetic merchant-name workload does not exercise registered merchant row contention. Use the PostgreSQL concurrency tests in `test_merchant_identity.py` for that case.

### Repeatability gate

Predeclare at least two fresh Compose projects on the shared machine and two independent hosted trials at the same revision. Select only `repeat_pinned` in the HTTP workflow to run both hosted trials with all five tuning options enabled. The workflow keeps both artifacts even when one trial misses. For single runs enable all five tuning options, including replica affinity on CPUs 0 and 2. Keep every report, including failed trials. Use the same build, configuration and database initialization throughout. For local runs, save each artifact before starting the next project. Record host and source provenance separately.

The keepalive profile opens a TCP connection on each of the eight worker threads before scheduling each stage. No warmup payment is sent. The paired driver collects pending cyclic garbage before these connections open. Scheduled latency still includes every admission, HTTP request and response. Clock deadlines, rate, stage duration, eight slots, 250 ms p95 limit, synchronous durability and no-retry behavior are unchanged.

From the repository root, run the offline comparison on all the reports in the declared series.

```sh
PYTHONPATH=backend python -m app.loadtest.repeatability \
  --local local-a.json local-b.json --hosted hosted-a.json hosted-b.json
```

A single miss, missing recovery evidence, duplicate run ID, incomplete report or changed profile fails the series. The command checks report consistency and accepts host labels supplied by the operator. It cannot authenticate a report, detect omitted trials or establish a production availability guarantee. Older pilots lack per-run IDs and require a new series.

### Sizing client concurrency separately

The original eight-slot workload remains the default. At 100 arrivals per second, a complete pause of roughly 80 ms can exhaust eight empty slots. To test a larger client pool, explicitly choose `client_slots=24` alongside `repeat_pinned`, or export `SENTINEL_PILOT_CLIENT_SLOTS=24` locally. This allocates one worker per potential simultaneous request over 240 ms of burst traffic. It does not modify the server, four agents, admission deadlines, decision mix, database durability or latency target. There is no queue beyond the reserved slots.

Evaluate this separate series using `--slots 24`. The default gate rejects it. Each stage reports `saturation.peak_reserved` and `saturation.admissions_above_eight`. The latter counts successful reservations with nine or more slots occupied, including the new reservation. It does not predict how an eight-slot run would have behaved. Report both configurations and all misses separately.

Keep the hosted architecture fixed throughout a declared series. `arm64` selects the public Ubuntu 24.04 ARM64 runner. The default is Ubuntu 24.04 x86-64. Each job summary records its architecture, logical CPU count, revision and trial number. Archive that provenance with the reports. Do not pool results from different runner architectures when assessing repeatability.

### Eight-slot x86 socket trials

For disposable, single-host Compose projects only, append `docker-compose.http-socket.yml` to the pinned, warm-pool, buffered WAL profile. Start with a new database volume for each trial. The PostgreSQL image initializes password-authenticated local connections. The initialization job rejects local rules other than SCRAM before the API starts. Only the two API replicas mount the socket directory as read-only clients. The normal deployment and the default pilot continue to use TCP.

On GitHub choose `repeat_pinned=true`, `local_socket=true`, `client_slots=8` and `arm64=false`. On the shared x86 machine use the same eight slots with paired scheduling and keepalive. Preserve both JSON reports per host including misses. From the repository root run

```sh
PYTHONPATH=backend python -m app.loadtest.repeatability --socket --x86 \
  --local local-a.json local-b.json --hosted hosted-1.json hosted-2.json
```

The verifier checks the driver architecture, eight-slot occupancy, and all twenty runtime connections at both snapshots. PostgreSQL identifies Unix socket clients by a null address and port −1. The snapshots cannot detect a short-lived connection between samples. No rate, deadline, slot, durability or recovery thresholds change. These results describe co-located services and do not characterize a remote database.

For a separate Linux experiment, select `sync_writes` or append `docker-compose.http-sync.yml` last and use `--sync-writes` when comparing reports. PostgreSQL performs synchronous WAL writes with `open_datasync` instead of the usual separate `fdatasync`. WAL I/O timings are enabled. Inspect the write time as well as the sync time since the cost can shift between them. When the hosted runner exposes a separate ext4 or XFS mount at /mnt, this option places the disposable database there. Otherwise Docker's disk-backed volume remains in use. The job summary records the placement. Use only for disposable tests. No data is expected to survive runner destruction.

The paired primary timer sleeps until the last 100 microseconds and polls until the scheduled instant, limiting planned polling to 1% of one logical CPU at 100/s. Its backup still wakes one millisecond after the original due time. The original scheduled timestamp governs latency and the one-interval drop rule for both.

For a fresh disposable database, select `preallocate_wal` or add `docker-compose.http-preallocate.yml` after the socket overlay. This asks initdb for 512 MiB WAL segments to avoid repeated segment creation during the pilot. Allow several GiB of extra disk space. Compare the WAL filenames before and after to see whether the workload remained in one segment. Use `--preallocate-wal` for the repeatability check. Keep large-segment trials separate from the standard 16 MiB series. Existing volumes retain their original segment size. Larger segments can increase disk use and delay archival, so this experiment does not change production defaults.

### Normal background intervals

The CI overlay accelerates finance monitoring and provider polling to one second each. For a separate deployment-like experiment, enable `normal_intervals` or append `docker-compose.http-cadence.yml`. Both loops remain active on each replica at the application defaults of 30 and 15 seconds respectively. The pilot samples both settings in seconds from each container. Use `--normal-intervals` with the repeatability verifier and keep these reports separate from the one-second series. The paired scheduler uses a 0.5 ms Python thread switch interval in its child process only. Neither the admission deadline nor the slot accounting changes.

Select `distinct_cores` with `repeat_pinned` to reject a single reported core and avoid placing both API processes on sibling threads. On Linux run `python backend/app/loadtest/placement.py` and export the three printed variables before starting Compose and the pilot. The launcher prefers two other logical CPUs for the clock pair. Verify these trials separately with `--distinct-cores`. The reported package and core IDs describe the guest topology. They do not establish that the underlying hypervisor reserves dedicated hardware.

### Evaluation admission

The synchronous evaluation dependency authenticates the API key or browser session and checks the same per-subject quota on one worker before validating the transaction body. Authentication closes its database session before contacting Redis. Database-backed credential reads project just the authority fields and retain the shared row lock for claim and authorization checks. The active policy, dispatch guards and durable claim still run on every applicable request. There is no cross-request credential cache. A Redis error returns HTTP 503 and a quota denial retains HTTP 429 with Retry-After.

For a comparable eight-slot run enable `repeat_pinned`, `distinct_cores`, `normal_intervals`, `sync_writes` and `local_socket`. Leave `arm64` and `preallocate_wal` off. Verify both pairs together with `--distinct-cores --normal-intervals --sync-writes --socket --x86`. Do not combine profile variants or count an individual passing trial as a repeatability pass.

### Opt-in PostgreSQL prepared statements

Select `prepared` alongside the socket and warm pool options, or append `docker-compose.http-prepared.yml` after those overlays and rebuild both APIs. Only the API images add psycopg 3.3.11. Provisioning and normal installations keep psycopg2. Before accepting traffic each warm runtime session must demonstrate generic plan reuse on a harmless query via `pg_prepared_statements`. Both database snapshots count sessions labelled `sentinel_prepared`. This verifies driver capability and session identity, without measuring the plan choice of every payment query. The driver's bound `set_config` call keeps the same transaction-local reader scope. Use `--prepared` when verifying this separate series. Use a direct disposable PostgreSQL connection, without transaction pooling or external plan management.

### Prepared plans and credential reads

Psycopg 3 clears its prepared statement cache when an active transaction rolls back. Closing a standalone authentication session with an unfinished SELECT therefore affected the next payment to borrow that connection. Standalone fingerprint and subject reads now finish successfully in their own transaction. Exceptions still roll back. A caller-supplied session retains ownership of its transaction and all locks. Authority values are read from the database on every lookup.

For a diagnostic run only, append `-c shared_preload_libraries=pg_stat_statements -c pg_stat_statements.track_planning=on` to the disposable PostgreSQL startup options and create the extension in the empty pilot database. Compare calls, plans and total plan time for the same query shapes using the runtime role's statistics. Inspect statements locally because utility statements may include sensitive values. Avoid resetting statistics on a shared database. Turn off profiling before measuring capacity. The PostgreSQL integration test uses a one-connection pool to check that plans survive repeated successful authentication, that a reader's transaction-local scope expires on commit and that revocation remains immediately visible.

### Spreading disk writes during the HTTP pilot

On PostgreSQL 16, enable both `sync_writes` and `spread_checkpoints` in the HTTP workflow, or apply `docker-compose.http-checkpoints.yml` after the sync overlay. To test both changes together, also select `preallocate_wal` on fresh volumes. Keep adequate disk space for 512 MiB segments. These options affect disposable pilot databases only.

The checkpoint profile increases the timeout from 5 to 12 minutes, targets 95% of the interval for writing dirty buffers and requests kernel writeback after 128 KiB. This can reduce repeated full-page images and large writeback bursts. The tradeoff is more WAL to replay after a crash. Size-triggered checkpoints remain enabled. Commits still require synchronous WAL writes, fsync and full-page protection.

Pass `--spread-checkpoints --sync-writes` to the repeatability gate, plus `--preallocate-wal` if selected. Both snapshots must match the profile. Completed timed checkpoints and buffers written must increase with no statistics reset. Compare deltas in checkpoint sync time, WAL bytes, full-page images and WAL write time across trials. Checkpoint write time includes pacing sleeps. These aggregate counters cannot attribute an individual missed arrival to disk latency.

### Work inside the agent lock

The HTTP pilot reports three nested authorization durations in milliseconds. `evaluation_totals` covers budget and attempt counts. `attempt_history` covers appending the attempt and reading behavioral history when needed, including conversion to immutable observations. `risk_score` covers scoring provisional approvals. These are wall times and include any descheduling. They overlap the enclosing authorization duration. The separate `agent_lock` duration includes the database call to acquire the advisory lock.

For recurring payments, adjacent identical risk observations within one query can share a single immutable object. Every row still passes the timestamp check and contributes separately in its original order. When the first two eligible rows differ, the remaining rows use direct conversion. No history survives the request in a cache. There is no change to the history limit, scoring inputs, payment states or lock boundaries.

### Transaction visibility and driver scheduling

PostgreSQL revision `0019_transaction_scope` wraps the existing service role predicate on transactions in an uncorrelated SELECT. This lets PostgreSQL evaluate the transaction-local setting once per statement when counting partial velocity minutes. A prepared statement still checks the current role on every execution. The policy for scoped readers, the explicit write check and transaction locks are unchanged. Use the normal migration procedure above. Downgrading to 0018 restores the row-by-row expression.

In paired, distinct-core trials the driver excludes the primary timer's logical CPU from the HTTP worker mask. The two spawned timer threads still pin themselves separately. The report records the driver's actual allowed CPUs. This does not reserve the core against database tasks, other processes, or sibling threads. Deadlines, reservation order and the eight-slot bound are unchanged.

### Diagnostic burst sampling

Select **trace_waits** in the manual HTTP workflow or set `SENTINEL_PILOT_TRACE=1` for the disposable launcher. Sampling is off by default. The repeatability gate rejects instrumented runs. Compare against fresh unsampled runs with the same settings. Sampling can itself perturb timing.

One observer issues sequential autocommit queries to PostgreSQL 16 through a persistent Compose psql process about every 9 ms during the burst. Only aggregate counts leave PostgreSQL. The observer checks for standalone COMMIT or END inside PostgreSQL without returning statement text, session identifiers or payment data. Each `with_activity` value counts samples with at least one matching session. Categories can overlap across sessions. WAL includes WALWrite and WALSync events, including lightweight lock waits with those names. An active session with no wait event may be running or waiting to be scheduled.

The driver joins samples after the stage by monotonic timestamps. The `before_drop` group covers the union of the eight arrival intervals before each missed scheduled tick (80 ms at 100/s). The `nearby_clean` group uses the first available eight-admission interval ending 16 ticks earlier, 16 later, 32 earlier or 32 later, excluding the pre-drop group. Overlapping windows are counted once per group. Samples spanning a boundary are excluded. Each group reports sample counts, observer wakeup delay and round-trip percentiles. The latter includes Compose and database time. Wakeup delay measures the observer thread only. Missing coverage, long stalls with no samples and selection by drop time limit attribution. These data alone cannot establish the cause of a particular drop.

### Velocity at a busy cutoff

A rolling window includes both endpoints. PostgreSQL service sessions use the transactionally maintained `attempt_minutes` projection. A window from 10:00:15 to 10:02:15 counts the remaining part of 10:00 starting at second 15, adds the totals for 10:01 and 10:02, and subtracts rows after 10:02:15 but before 10:03. Attempts exactly at 10:02:15 remain in the total, including duplicate timestamps and blocked purchases. The attempt written by the current evaluation still follows this check under the agent lock.

For live authorizations the final index range is usually empty. A historical cutoff near the start of a dense minute can cost more if many attempts follow it. Scoped readers, SQLite, single-minute buckets and the last representable UTC minute use direct inclusive counts. This change needs no new table, trigger or migration.

For comparison, run the same prepared context query as the restricted runtime role on a disposable seeded database. Check results against inclusive raw counts before comparing execution time. Inspect the actual rows and buffers on the upper `ix_agent_event` scan. Keep database profiling separate from the full untraced HTTP pilot.

### Payment writes and direct blockers

Revision `0020_payment_writes` drops the single-column payment state index. The recovery index starts with state and also orders stale dispatches by update time. State-only scans may now read a wider index. The PostgreSQL exposure trigger looks up the immutable source transaction once when a payment changes state against the same request. It still resolves each side's budget day separately and reads both sources when a request changes. State totals, ledger entries and synchronous commit boundaries are unchanged. Follow the drained migration procedure above. Reverting to 0019 rebuilds the index and restores the second lookup, so allow time and space for the rebuild.

With **trace_waits**, `lock_advisory`, `lock_transactionid`, `lock_tuple` and `lock_other` distinguish waiting resources. For active lock waiters, `pg_blocking_pids` can include earlier incompatible queue entries. `blocker_seen` includes idle runtime blockers. `blocker_commit` and `blocker_wal` require active blockers and can refer to different sessions. `blocker_commit_wal` requires both on one blocking session. Counts describe sample presence, not lock durations. A lock can clear between the activity snapshot and blocker lookup. An unmatched sample cannot rule out contention.

### Per-agent lock occupancy

Revision `0021_exposure_scope` evaluates the transaction-local service scope once per projection scan on PostgreSQL for `payment_exposure` and `attempt_minutes`. The check runs again on each execution of a prepared statement. Owner, reviewer and agent reads still use the scoped source tables. Follow the drained deployment procedure above. Downgrading to 0020 restores the per-row checks. Only the projected behavioral history converts numeric amounts to double precision in PostgreSQL before transfer to the float-based scorer. Stored amounts and budget arithmetic retain their exact types.

For successful PostgreSQL requests, `agent_lock` measures the call to acquire the exclusive advisory lock. `agent_held` measures the interval from the return of that call through commit acknowledgement, including `authorization_commit`. These application timings include scheduling and transport effects. They cannot give the exact instant PostgreSQL released a lock. Phase durations accumulate across repeated evaluations within one request. Never subtract independent percentiles to infer a hold time.

The optional observer reports `blocker_active`, `blocker_idle_tx` and `blocker_idle_tx_5ms` for direct runtime blockers across all lock types. The last field requires at least five milliseconds in the current idle-in-transaction state as of observer statement start. It measures a gap between database calls. It cannot distinguish application work from a descheduled worker. Counts describe samples and may overlap. Use uninstrumented trials for the repeatability gate.
