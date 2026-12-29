# Offline PostgreSQL recovery drill

Use this procedure for a **planned, quiesced test backup** and an isolated restore. The verifier checks a selected inventory and financial consistency. It cannot determine whether an external system processed a request after the snapshot. It never authorizes resumption.

## Contain and capture

1. Record the incident owner, UTC start time, intended recovery point, service recovery deadline and last independently confirmed provider event. Keep a separate record of changes after the recovery point.
2. Block new traffic, enforce the deployment pause on every replica and isolate outbound provider and notification traffic. Stop producers, schedulers and workers, including old replicas. A pause cannot recall a transmitted request. Drain active work and retain evidence of uncertain outcomes. If necessary, use the existing database emergency freeze from the backend directory.

   ```sh
   python -m app.ops.freeze --reason "Planned isolated restore drill"
   ```

3. Use a trusted administration host with the deployed backend environment and a **restricted runtime** database connection in SENTINEL_DATABASE_URL. Use the same application revision on both sides. Keep the source quiescent from before the baseline through dump completion. Use a fresh private directory for each run. The following assumes a POSIX shell, PostgreSQL client tools, preconfigured database service profiles and a protected password file.

   ```sh
   set -eu
   umask 077
   export SENTINEL_DISPATCH_PAUSED=1
   python -m app.ops.recovery baseline > baseline.json
   pg_dump --format=custom --file=backup.dump --dbname='service=sentinel_backup_source'
   ```

   The backup profile must have complete read access. Encrypt the archive, record its independent checksum, and protect the baseline and backup identity separately from the archive. Never post either artifact to CI logs. Baseline creation succeeds with pending work so the operator can review it. Discard partial output on any failure.

## Restore in isolation

Use a fresh empty database in a different isolated environment. Verify archive provenance before restoring. Pre-create the expected roles and restore as the trusted migration owner. Keep all application processes stopped. Confirm the restore profile and runtime connection both target the isolated copy. Never restore over an active database.

```sh
pg_restore --single-transaction --no-owner --dbname='service=sentinel_restore_copy' backup.dump
```

Provision restricted grants on the copy using the deployment procedure if necessary. Switch SENTINEL_DATABASE_URL to the copy's restricted runtime connection using the secret manager. Keep the deployment pause set. The restored database guard must also be frozen. If either check fails, contain the environment and investigate before retrying.

```sh
result=0
python -m app.ops.recovery verify < baseline.json > verification.json || result=$?
printf 'Recovery check exit %s\n' "$result"
```

| Exit | Meaning | Operator action |
| --- | --- | --- |
| 1 or unexpected failure | Incomplete verification, invalid input, unsafe configuration or inconsistent data | Keep isolated. Review the error category, restore provenance, schema and grants. Repeat from trusted evidence. |
| 2 | Inventory agrees but review items exist | Resolve uncertain dispatches, holds, jobs, notifications, incidents and missing delivery or settlement evidence before cutover. |
| 0 | No detected discrepancies or listed review items | Continue independent reconciliation and obtain explicit cutover approval. |

Only use the exit status of the verifier itself. The example captures it in `result`. A process-level pause flag is an assertion by the operator and cannot prove other replicas stopped.

## Coverage and limitations

A read-only repeatable-read transaction checks schema revision, restricted grants, row security, ledger and payment exposure triggers and the freeze. It streams counts and SHA-256 digests of ordered PostgreSQL JSONB rows for organizations, teams, budget plans, policies, merchant identities, transactions, decisions, review events, payments, dispatch claims, provider events, journal transfers, settlement lines and receipts. Payment error text and update timestamps are excluded because paused polling can change them. Use matching PostgreSQL versions, encodings and collations. Each command sees its own snapshot. Concurrent changes can invalidate the comparison.

The inventory does not cover every database object, session, credential, queue payload or operational setting. Verify those separately. A digest cannot authenticate a baseline an attacker can also replace. A matching backup may still be stale. For an unplanned point-in-time recovery without a trusted matching baseline, keep the deployment paused and reconstruct the gap from independent logs and provider evidence. Never generate a replacement baseline from the copy to claim recovery.

## Cutover and rollback

- Match each uncertain request to the original order, amount and merchant. Never resubmit an unknown dispatch. Check approvals, refunds, receipts, budgets and outstanding jobs against post-snapshot activity. Deduplicate notification redelivery with recipients.
- Reconcile identity changes and revocations independently. Rotate affected secrets and invalidate stale sessions. Prevent the previous primary from taking writes. Restore access to one controlled environment with dispatch still paused and verify readiness, audit reads and alert delivery.
- Record time to a verified service, the actual last recovered record and any missing activity. Compare with the pre-agreed recovery time and recovery point objectives. A synthetic dump duration alone establishes neither objective.
- Require the incident owner and finance reviewer to approve reopening. Resume through versioned controls and remove the external pause only after reconciliation. On unexplained changes, fence traffic again, preserve evidence and return to isolated investigation.

## Automated evidence

Container acceptance stops Redis and PostgreSQL separately, checks admission and readiness, then restores a custom archive to a disposable database. It checks a pending reservation, removes the database freeze on the copy to exercise the external pause, then refreezes and deletes one copied ledger transfer. The final verification must detect both the changed inventory and the incorrect balance. This destructive step belongs only in the throwaway CI stack.

The `attempt_mismatch` finding compares per-minute counts with all transaction records. The `exposure_mismatch` finding counts agent, day and payment state combinations whose derived balances disagree with source payments. Zero balances left after a state transition are valid. A nonzero count prevents a clean baseline. Keep writers stopped and reconcile the source records and derived balances before resuming. Direct runtime updates to the derived table are forbidden.

### Behavioral history consistency

With PostgreSQL revision `0017_risk_observations`, the paused recovery check reconstructs historical observations from transactions joined to payments in the `created`, `mock` and `captured` states. The `risk_history_mismatch` count includes missing observations, extra rows and rows where any projected field differs. A mismatch prevents a clean baseline. Keep writers paused and compare the source records to the projection with a privileged recovery operator. Restore from a verified backup or perform a reviewed rebuild from the intact source under a maintenance window before rerunning the check. Never edit merchant or payment data to force a match.

Include the projection in the same encrypted backup and retention boundary as the ledger. A restore must preserve the observation trigger, row security, service-only read policy and restricted grants. Verify the [deployment procedure](PERFORMANCE.md#behavioral-history-lookup) before unpausing.
