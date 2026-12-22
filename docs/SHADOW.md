# Shadow Mode v1 | Operator guide

Use a trusted, pseudonymized export for **one agent, one owner and one goal**. The worker compares two frozen AgentPolicy JSON snapshots using the same RuleEngine as the backend. It never launches the server, writes operational tables or calls a supplier. Output is advisory. Never use an APPROVE here as payment authority.

## Run the example from the repository root

Use Python 3.12 in a clean process without service credentials. Only standard library dependencies are needed.

```sh
cd backend
PYTHON=$(command -v python3)
mkdir -m 700 reports
env -i "$PYTHON" -B -S -m app.shadow examples/shadow/events.csv examples/shadow/baseline.json examples/shadow/candidate.json reports/observed.json
env -i "$PYTHON" -B -S -m app.shadow examples/shadow/events.csv examples/shadow/baseline.json examples/shadow/candidate.json reports/sequence.json --mode sequence
env -i "$PYTHON" -B -S -m app.shadow - examples/shadow/baseline.json examples/shadow/candidate.json reports/mirror.json --mirror < examples/shadow/events.csv
```

The sample reduces the transaction cap from ₹500 to ₹300. A ₹450 purchase becomes a block. In observed mode the next ₹300 purchase still sees ₹450 committed against a ₹700 daily budget. In sequence mode that first block frees hypothetical headroom so the ₹300 purchase passes. Expect **one** changed verdict in observed and mirror runs and **two** in sequence.

## Isolation for a pilot

Build the minimal image from backend. Use a dedicated input directory mounted read-only, a fresh empty output directory owned by UID 10001 with mode 0700, no injected secrets and no network. Use the approved image digest in deployments. The environment check is defense in depth. The deployment enforces the boundary.

```sh
docker build -f Dockerfile.shadow -t sentinel-shadow:local .
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 32 --memory 256m --cpus 1 -v "$PWD/examples/shadow:/in:ro" -v "$PWD/reports:/out:rw" sentinel-shadow:local /in/events.csv /in/baseline.json /in/candidate.json /out/report.json
```

For mirrors, pipe the export into docker run with -i, replace /in/events.csv with - and append --mirror. Fork from an asynchronous, bounded export queue outside the payment path. Never put a slow pipe in the authorization path. Emit one header and one physical CSV line per attempt. Close stdin at the batch boundary. Each provisional JSON line is flushed immediately. Commit analytics only after exit 0, a complete marker and matching dataset digest. A malformed later record invalidates the entire batch. Rotate batches before limits, deduplicate across batches upstream, monitor dropped events and enforce an external timeout. No automatic production traffic subscription is installed.

## Input contract

Use the exact header in [events.csv](../backend/examples/shadow/events.csv). UTF-8, schema 1, ordered by event time, file order breaks ties. Maximum 10,000 rows, 8 MiB total and 16 KiB per physical line. No multiline fields. Snapshots are limited to 128 KiB each. Use complete AgentPolicy.to_dict() snapshots, including active flag, owner, version, goal, time window and velocity. Policy limits are rupees with at most two decimals.

| Field | Source and units |
|---|---|
| request_id, agent_id | Unique pseudonymous request within batch and matching agent. Exporter must verify tenant scope before export. |
| occurred_at | ISO timestamp with offset or Z. Hours and budget dates are UTC. |
| merchant_id, merchant_name, category | Trusted historical directory snapshot. Apply consistent aliases to the policy lists and CSV. The engine compares canonical names. No provider verification occurs here. |
| amount_minor, currency | Positive integer paise and INR. |
| intent | Minimized historical intent. Goal comes exclusively from the frozen policies. Redaction may affect semantic matching. |
| prior_reserved_minor | Committed daily amount just before the attempt, including captures and outstanding reservations counted once. Blank means unknown. |
| prior_attempts, window_minutes | All earlier attempts, including blocks, in the recorded inclusive velocity window. Blank count means unknown. Windows must match both policies. |
| evidence | CLEAR, REVIEW or UNKNOWN from a trusted snapshot. Missing or stale required evidence must be UNKNOWN. Never source this flag from an agent. |
| observed | Recorded APPROVE, BLOCK, HOLD or UNKNOWN. For comparison only. |

## Interpretation and failure handling

- Observed mode reuses each recorded balance. Sequence mode seeds each UTC day from its first balance and carries each policy's approvals separately. It assumes no releases, refunds or subsequent hold resolutions and a complete stream of attempts. An unknown outcome taints the remaining simulated balance until the next day. Both modes keep observed velocity counts fixed.
- Missing history yields UNKNOWN. Deterministic blocks and holds stand. Semantic escalation maps to HOLD. Otherwise REVIEW produces HOLD and UNKNOWN evidence produces UNKNOWN. No model inference, behavioral recalculation, live credentials, merchant refresh or settlement verification. Results measure rule behavior under frozen assumptions.
- Rows refer to CSV record numbers including the header. Reports omit goals, identifiers, merchant names and intent. Treat amounts and metadata as sensitive. Disagreements exclude unknown verdicts. Changed verdicts include changes to or from UNKNOWN. Exposure totals are hypothetical. Review workload uses --minutes per HOLD (default 5).
- Use a unique output path per run. Exit 2 means rejection. No partial report is published and a previous file at that path may still exist. Reports use atomic replacement with owner-only permissions. Raw input is never copied to storage by the worker. Apply customer-approved retention to exports, reports and any stream logs.
- Run python -m pytest backend/tests/test_shadow.py -q from the repository root. Before partner deployment repeat with a real sanitized export and exercise container network denial, file permissions and resource limits on the target platform.

## Dashboard replay

Sign in as an owner or administrator. Select an agent with an active policy, open **Shadow**, and download the CSV header. Use the exact agent ID and velocity window shown. The API accepts a single UTF-8 CSV with at most 2,000 requests and 360 KiB before base64 encoding. A deployment with a lower HTTP body limit can accept less. Use the offline workflow for larger batches, custom policy pairs or a dedicated network-disabled runtime.

Set the hypothetical purchase and daily limits in rupees. Compare limits, switch between recorded and simulated budgets, and filter rows to investigate reasons. The JSON download contains the complete redacted report even when the table is filtered. Changing inputs or switching agents clears the previous results. The candidate is a hypothetical variation of the saved version and is never published. Replaying an old export against today's policy does not reconstruct the original policy in force.

The authenticated POST /shadow/replay endpoint accepts agent_id, policy_id, version, dataset (base64 of original CSV bytes), transaction_minor and daily_minor (positive integer paise), mode (observed or sequence) and minutes (1–120). It checks scope and the expected version before comparing. A stale policy returns 409. Refresh and review the new limits before rerunning. Malformed inputs return 422, excess rows return 413 and a busy or unavailable worker returns 503. The endpoint uses existing cookie CSRF protection and rate limits. Reports use Cache-Control no-store.

The web API receives the upload in memory. It sends the snapshot and CSV through a private pipe to a short-lived Python child with an empty environment, isolated imports, no inherited service descriptors and a six-second deadline. Each API process allows two concurrent comparisons. A Python audit hook rejects file opens, socket and subprocess events after import. This is application-level defense in depth. The child shares the API container's OS and network namespace. When OS-level egress isolation is mandatory, use the offline image with network disabled. Disable request-body capture in proxies and tracing. The dashboard does not store history, subscribe to live traffic or rerun external risk providers.

The container acceptance job also builds Dockerfile.shadow, runs the sample with a read-only root, no network and a temporary output mount, and exercises the dashboard API through the Compose gateway.
