# Sentinel — Agent Payment Trust Layer

Sentinel evaluates proposed agent purchases against an owner-configured policy, records its decision, and produces **APPROVE**, **HOLD**, or **BLOCK**. It is a test-payment research/demo application, not a production banking service.

[Shadow Mode and historical replay](docs/SHADOW.md) compares policy snapshots against CSV files or a mirrored stream in an isolated advisory worker.

[Merchant research with Exa](docs/MERCHANT_RESEARCH.md) includes optional commands for finding regulator notices and comparing them with media leads across refreshes. A human checks each lead. Search results never enter the payment decision flow automatically. The [optional scheduled monitor](docs/MERCHANT_RESEARCH.md#schedule-owner-scoped-review) matches domains to active owner records and saves review history.

[Dual-model review](docs/DUAL_REVIEW.md) compares independent OpenAI and Anthropic assessments of recorded risk signals under per-review and monthly spending limits. It is opt-in and has no payment authority.

[Blind decision review](docs/BLIND_REVIEW.md) samples original approvals, holds and blocks for two independent reviewers. Try six fictional purchases offline, adjudicate disagreements and verify a report with error rates, uncertainty and missing evidence.

## Decision flow

```mermaid
flowchart TD
    A[Scoped caller] --> P[Load owner policy and trusted goal]
    P --> L[Acquire per-agent database lock]
    L --> R[Exact money and policy checks]
    R -->|Violation| B[BLOCK]
    R -->|Velocity| H[HOLD]
    R -->|Ambiguous intent| M[Scoped retrieval and reasoner]
    R -->|Canonical goal restatement| S[Behavioral risk]
    M -->|Approve| S
    M -->|Unclear or unavailable| H
    M -->|Reject| B
    S -->|High heuristic score| H
    S -->|Allowed| O[Commit approval and budget reservation]
    O --> G[Claim durable payment outbox]
    G --> T[Razorpay test order or explicit mock]
```

Hard restrictions use deterministic comparisons. An exact normalized restatement of the authorized goal is a fast path; added purpose or changed wording requires semantic review. Explicit override patterns block before calling a model. Missing live-model credentials use conservative, clearly labeled mock reasoning, never fabricated live results.

## Main guarantees and boundaries

- Separate admin, owner, reviewer, and agent credentials with agent/owner scopes.
- Server-owned goals and processing time for submitted live API requests. Agents cannot edit policies or resolve holds.
- HttpOnly, revocable browser sessions; credentials are not bundled into frontend assets.
- A PostgreSQL advisory transaction lock serializes policy updates, evaluations, and review per agent, including first policy creation.
- Exact integer-paise comparisons and numeric persisted amounts. Full-ledger SQL budget totals and velocity counts are independent of the bounded behavioral history.
- Every approval commits a reservation and a payment outbox entry before external IO.
- Atomic payment claims, stable request replay, and refusal to blindly retry unknown gateway outcomes.
- Only an unresolved HOLD can be reviewed, once, with current hard-policy and allowance checks. Original verdict and reviewer event remain separate.
- Payment reservations, created orders, mock orders, unknown outcomes, and captured payments are distinct. Created or unknown orders keep allowance reserved; order creation is not settlement.
- PostgreSQL stores accepted jobs atomically. Renewable leases fence authorization and completion; delivery is **at least once**, protected by durable request IDs and payment claims. Redis Streams remain a development compatibility option.
- Distributed quotas use Redis server time and an atomic sliding-window script. Redis mode never silently falls back to a private process queue.
- AP2-shaped unsigned JSON cannot authorize payments: the HTTP adapter returns 501 until authenticated protocol support is implemented.
- Live Razorpay keys are rejected. Only `rzp_test_` keys or explicit local mocks are supported.

## Start the local demo

Prerequisites: Docker/Compose, Python 3.12, and Node 22 for frontend development.

```bash
python3 scripts/setup_dev.py
docker compose up -d --build
docker compose exec backend1 python -m app.demo.reset_and_seed --confirm-reset
```

Open **http://localhost:8000**. Sign in using the generated local-admin credential stored in `backend/.env`. Keep that file private. The setup script refuses to overwrite existing environment files.

The seed resets demo data and produces 18 transactions: 6 APPROVE, 2 HOLD, and 10 BLOCK. Reset is disabled in the production profile. Never run it against valuable data.

Compose runs PostgreSQL (including the authoritative job queue), Redis quotas, migrations, two non-root backend replicas, the built frontend, and a loopback-bound nginx gateway with dynamic upstream DNS. Database and Redis ports are not published. Backend containers have no development reload or source bind mount.

For frontend development:

```bash
cd frontend
npm ci
npm run dev
```

Vite proxies `/api` to the local backend. Never put an API key in `VITE_` variables. Only non-secret frontend configuration belongs there.

The [developer quickstart](docs/DEVELOPER_QUICKSTART.md) runs an isolated payment flow through the HTTP API and shows what each decision does to the budget.

## Access configuration

`SENTINEL_CREDENTIALS` is a server-side JSON array. Every entry needs a unique 32+ character key, unique subject, and role:

| Role | Scope and permissions |
|---|---|
| `admin` | Administration, evaluations, review, metrics, reconciliation |
| `owner` | `owner_id`; manage own policies and submit/review own agents |
| `reviewer` | `owner_id`; read and review that owner's agents |
| `agent` | `agent_ids`; submit/read permitted agents; cannot manage policies or review |

Browser login exchanges a human credential for an eight-hour HttpOnly session. Cookie mutations require an allowlisted Origin and `X-Sentinel-CSRF: 1`. Rotating/removing the credential revokes its sessions. Service callers use `X-API-Key`.

Compose uses shared database authority: the initialization job seeds the configured registry once, storing only key hashes. The Access tab supports audited create/rotate/revoke/scope operations. Restarting with old environment values never resurrects a revoked key. Production requires `SENTINEL_AUTH_BACKEND=database`. The configured-key fallback is development-only. The production profile requires PostgreSQL with its durable job queue, Redis quotas, scoped credentials, explicit HTTPS origins/hosts, an explicit live model, a strong webhook secret, current migrations, and Razorpay **test** credentials. Production also enforces restricted DB grants, PostgreSQL/Redis TLS and an operational alert destination. [The Kubernetes renderer](docs/DEPLOYMENT.md) provides pinned images, separate migration/runtime secrets, TLS Gateway API routing and redundant serving tiers; the base Compose gateway remains a local HTTP demo.

## API overview

| Area | Routes |
|---|---|
| Session | `POST /auth/login`, `GET /auth/me`, `POST /auth/logout` |
| Policies | `POST /policies`, `GET /policies`, `GET /policies/{agent_id}`, `GET /policies/{agent_id}/budget` |
| Transactions | `POST /transactions/evaluate`, `POST /transactions/evaluate-batch`, feed/search/pagination/summary/scenarios |
| Background work | `GET /jobs`, `GET /jobs/{job_id}`, `GET /jobs/batch/{batch_id}` |
| Simulations | `POST /simulate`, `POST /simulate-async` (disabled in production profile) |
| Review | `POST /holds/{request_id}/resolve` |
| Provider | Signed `POST /payments/webhook`; admin reconciliation endpoints; scoped pending-only `POST /payments/{request_id}/cancel` |
| Evidence | `GET /eval/report`, scoped `GET /feedback/cases`, admin `GET /metrics` |
| Health | `GET /health` |

With Compose, prefix API routes with `/api`. Reconciliation requires a known provider order ID; Sentinel fetches it and verifies request correlation, INR currency, and exact amount before updating state. Unknown outcomes remain reserved until reconciled. Captured-state webhooks require a valid HMAC signature and are deduplicated.

## Test and evaluate

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements-dev.txt
REDIS_URL=redis://localhost:6379/0 .venv/bin/python -m pytest backend/tests -q --timeout=45
cd frontend
npm ci
npm test
npm run lint
npm run build
```

Tests default to a disposable SQLite database. Set `SENTINEL_TEST_DATABASE_URL` to a dedicated PostgreSQL database whose name ends in `_test` to exercise cross-connection PostgreSQL locking. Tests never use the application's configured database or provider keys. Redis tests use isolated namespaces.

The [November 17 implementation run](https://github.com/TheMS1314/sentinel/actions/runs/44141841334) passed 320 backend tests, 19 frontend tests, 39 Compose checks, 11 Gateway API/TLS checks and 22 application checks in Kubernetes. The application checks cover verified PostgreSQL and Redis TLS, rejection of plaintext and untrusted certificates, and ledger persistence after replacing the PostgreSQL pod on the same volume. Kind uses mock model and payment providers. See the [implementation audit](docs/IMPLEMENTATION_AUDIT.md) and [branch CI](https://github.com/TheMS1314/sentinel/actions?query=branch%3Acodex%2Fsentinel-hardening) for current results.

```bash
PYTHONPATH=backend .venv/bin/python -m app.eval.eval_harness
PYTHONPATH=backend .venv/bin/python -m app.eval.eval_harness backend/data/hard_dataset.json
PYTHONPATH=backend .venv/bin/python -m app.eval.eval_harness backend/data/prevalence_dataset.json
PYTHONPATH=backend .venv/bin/python -m app.fuzz.run
PYTHONPATH=backend .venv/bin/python -m app.loadtest.run --requests 100 --workers 4 --agents 10
```

Evaluation, fuzzing, and the pipeline benchmark run in separate processes against disposable databases and mock payment gateways. The evaluator records model settings, actual model outcomes, and a dataset fingerprint. Set `SENTINEL_EVAL_REQUIRE_LIVE=1` with model credentials to require at least one successful live model response and reject fallbacks. The [curated feedback experiment](docs/FEEDBACK_EVALUATION.md) defaults to mock reasoning and requires an explicit live opt-in. To compare retrieval, repeat the same evaluation with `SENTINEL_DISABLE_RETRIEVAL=1` and archive both outputs. The project does not claim retrieval benefit without such evidence.

The [decision quality guide](docs/FEEDBACK_EVALUATION.md#measuring-decision-quality) shows how to measure unsafe approvals, unnecessary holds and blocks, requested amounts and confidence intervals. Optional limits fail the offline evaluation when the evidence is insufficient.

Current refreshed offline reports: golden **89/89**, synthetic prevalence **500/500**, hard **14/16** with conservative mock reasoning, fuzz **187 cases / zero selected invariant violations**. The two hard-set misses are conservative holds where constructed labels expected approval. These are not real-world fraud-detection rates or live-model quality measurements.

Behavioral weights and the distribution-monitor threshold remain uncalibrated heuristics. Monitor alerts never change authorization. [Feedback curation and time-split experiments](docs/FEEDBACK_EVALUATION.md) require independent labels and recorded ledger history; they never automatically retrain or expand authority.

## Risk intelligence extension

The administrator dashboard now includes **Risk intelligence**: expiring local threat indicators, owner-scoped merchant cyber-risk profiles, descriptive multi-agent merchant correlation, and a separate emergency dispatch guard with a freeze and exact rolling count/amount limits. Intelligence can restrict a decision; it cannot expand owner policy authority. Current confirmed threats are checked again before dispatch.

Recorded Future/RiskRecon now have bounded, schema-validated read-only adapters with versioned bindings and stale-evidence dispatch checks; their **licensed live verification has not run**. Mastercard Decision Intelligence/Safety Net are not connected; Sentinel supplies its own local signals and emergency guard. Local records are labeled operator or synthetic evidence; unknown identity and absent local matches are not safe ratings. The dispatch guard runs inside Sentinel, not on a payment network. See the [design, controls, API and integration path](docs/RISK_INTELLIGENCE.md).

Run migrations before using these controls on an existing database. Paused payments retain their reservations and can resume while their five-minute default approval is valid. Pending-only cancellation and expiration release undispatched reservations; unknown outcomes require reconciliation. Review pending work before unfreezing.

## Existing installations

Back up the database, then run Alembic migrations using the configured backend database:

```bash
docker compose run --rm db-init
```

Migration preserves transaction and decision history, adds provenance/review/payment/session records, conservatively reserves historical approvals as unknown, and disables legacy policies without an explicitly configured authorized goal. Owners must re-save those policies. Duplicate historical version numbers require explicit operator resolution; migration refuses to guess. Existing model/provider results are historical evidence, not automatically reverified results.

## Limits

Production requests require an owner-scoped registered merchant ID; its name, category and domain come from the server directory and are version-bound to dispatch. These are operator-attested identities, not acquirer-verified settlement recipients. Legacy development requests may still assert merchant strings. The project does not implement real customer charging. AP2 cryptographic verification is unsupported and cannot authorize an order. Provider test credentials and live LLM keys are needed to verify those external integrations. Database administrators remain trusted; these records are not a cryptographically immutable audit system. Redis AOF `everysec` can lose recent writes on a host crash, and shared dependencies remain single points of failure in this local topology.

More detail: [architecture](docs/ARCHITECTURE.md), [production engineering and operations](docs/PRODUCTION_READINESS.md), [gap-by-gap changes and verification](docs/HARDENING_REPORT.md).


## Gap closure and release status

[The remaining gap register](docs/GAP_REGISTER.md) separates implemented software from external proof. The dashboard now includes Access, Merchants, Operations and Providers, in addition to policy/review/risk controls. Use [incident operations](docs/OPERATIONS.md), [deployment configuration](docs/DEPLOYMENT.md), [commercial adapter contracts](docs/PROVIDER_CONNECTIONS.md), [opt-in integration verification](docs/INTEGRATION_VERIFICATION.md) and [independent feedback evaluation](docs/FEEDBACK_EVALUATION.md) for the current implementation. Payments remain test-only. A passing CI run does not establish live settlement or production readiness.


Provider refresh can now be explicitly scheduled with durable leases, crash recovery and response fencing. Mapping review is bound to merchant identity versions; an identity edit cannot silently reattest its old provider mapping. Scheduling is disabled by default and requires both deployment and per-binding opt-in. Evaluation/contract reports are saved atomically with private permissions from creation. See [provider controls](docs/PROVIDER_CONNECTIONS.md).

The Kubernetes bundle now references a platform-managed GatewayClass and emits Gateway API v1 routing resources, with HTTP-to-HTTPS redirect, same-namespace route attachment and explicit TLS Secret references. Install a maintained compatible controller before rollout; the former community ingress-nginx dependency is removed. [Deployment and cutover instructions](docs/DEPLOYMENT.md).


## Integrated rollout

See [performance checks](docs/PERFORMANCE.md) for paced PostgreSQL and HTTP workloads and how to interpret missed arrivals.

See the [offline recovery drill](docs/RECOVERY.md) for backup verification, outage checks and cutover decisions.

Read [Shadow Mode](docs/SHADOW.md), [team isolation](docs/ORGANIZATIONS.md), [shared budgets](docs/BUDGETS.md), [the Python SDK](sdk/python/README.md), [independent review](docs/APPROVALS.md), [notification delivery](docs/APPROVAL_EVENTS.md) and [financial reconciliation](docs/FINANCE.md) together. The current database revision is `0017_risk_observations`. Drain old API and worker processes, back up the database, run the complete migration chain and reapply runtime grants before admitting traffic. Never run mixed writer versions.

- Before rollout, check both bootstrap configuration and the registry for reserved identities `internal`, `legacy`, `system` and `privileged-operator`. Replace any such credentials under new subjects and maintain a separate active permanent administrator. Reserved subjects cannot sign in.
- Scope changes issue a replacement key, invalidate prior sessions and retain the original expiry. Save the new credential when issued. A revoked credential requires explicit rotation before a scope change.
- Development simulation endpoints record scenario history but do not reserve or dispatch payments. Scenario holds cannot become payable. Development scenarios can affect recorded attempt history. Use the isolated replay worker for comparisons without operational writes.
- Select team approval thresholds explicitly and keep destination URLs disabled until the receiving system is trusted for all teams. Shared budget and approval history are outside historical shadow replay.

## License

Copyright 2026 Meer Patel. Sentinel is licensed under the [Apache License, Version 2.0](LICENSE). Third-party dependencies retain their own licenses.
