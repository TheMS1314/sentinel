# Shared monthly budgets

Managed teams (owner IDs beginning with `orgteam:`) require a published budget before spending. Legacy owners retain their individual policy checks. Each organization has one active plan for all its managed teams. Plans persist across UTC calendar months. Only INR is supported.

## Publish and verify

A platform administrator using database-backed authentication can open **Access → Organizations and teams → Open budget**. Enter rupees with up to two decimal places. Give teams sharing a department the same department ID and limit. Check assignments before publishing. Once assigned, a team cannot move departments because that would reattribute existing commitments.

Through the API, first GET `/organizations/{organization_id}/budget`. POST the entire plan to the same path using the returned version. Replace the example key with the actual team ID. The API accepts integer paise only.

```json
{
  "expected_version": 0,
  "organization": 100000,
  "departments": {"research": 80000},
  "teams": {
    "orgteam:actual": {"department": "research", "limit": 60000, "per_agent": 50000}
  }
}
```

The response includes version, UTC month, limits and committed amounts. Missing usage keys represent zero. A 409 indicates a stale version or changed department assignment. Reload and review before resubmitting. A 422 can indicate a missing team, foreign team, unused department or invalid amount. Include all teams, up to 500. Publish a new version after adding a team.

## Accounting and recovery

- Every approval must fit the organization, department, team and individual monthly limits as well as existing transaction and daily rules. Each agent gets its own per-agent cap. Children can share a smaller parent pool. Zero prevents new spending. Lowering a limit preserves prior commitments.
- An otherwise approvable request without a plan or team allocation goes to HOLD. A UTC hour change during evaluation also requires re-evaluation. Review approval checks the latest plan, clock and commitments again. A cap violation blocks automatic approval and prevents a reviewer from approving a hold.
- Pending, processing, unknown and created payments remain committed across month boundaries. Reconcile uncertain outcomes before releasing funds. Captured and mock payments count in the original reservation month, using the request timestamp for older rows without a budget day. Failed, cancelled and expired payments release capacity. Refunds do not restore capacity. Holds, blocks and simulations reserve nothing.
- PostgreSQL uses READ COMMITTED. The existing agent lock precedes a transaction-scoped organization lock for the final check. Plan changes take the credential administration lock then the same organization lock. Usage is aggregated from payment records. A reservation and its audit event commit together before dispatch. On a transient database error retry the identical payload with the original request ID. Never create a second ID to resolve an uncertain outcome.
- Inspect budget_published and shared_budget_check control events alongside decision and payment records. A successful reservation does not confirm settlement.

## Rollout

Back up the database and drain all old writers. Apply all migrations through 0019_transaction_scope, rerun runtime grants and verify startup privilege checks. Deploy matching API and worker versions together. Keep spending paused until an administrator has published each plan and checked existing commitments. Exercise exact-limit, over-limit, stale-edit and review cases in the test environment before reopening traffic. To reverse a configuration mistake, publish corrected limits with the current version. Schema rollback requires a reviewed backup restore and payment reconciliation with writers stopped.

The burst regression verifies consistency with eight workers and 100 requests. Benchmark lock waits and ledger query latency against expected tenant volumes before setting throughput targets. The offline historical replay tool does not reconstruct shared plan history. Keep replay reports scoped to the rules they evaluate.

## PostgreSQL authorization under accumulated history

Revision `0016_payment_exposure` groups payments by agent, original budget day and current state. It backfills these totals under a payment write lock. A database trigger subtracts the old amount and adds the new amount in the same transaction as a payment change. It uses the transaction date when the original budget day is absent. The runtime can read these totals only in service scope and cannot modify them directly. A missing source balance or negative total aborts the transaction.

The agent check sums that day's commitments. The organization check joins the daily totals to distinct agent assignments, including open exposure from prior months. Policy versions never create another copy of an agent's spend. Both checks keep the existing agent and organization locks. Velocity counts every attempt, including blocks. The attempt_minutes trigger counts rows by agent and UTC minute. PostgreSQL service sessions count the initial partial minute directly, sum the following minute buckets through the cutoff minute, then subtract attempts strictly after the cutoff in that minute. A single statement sees all three components and the financial totals in the same snapshot. This preserves inclusive microsecond boundaries. An agent with no created, mock or captured exposure skips the behavioral history lookup. Otherwise the existing history window and filters apply.

Scoped reads, reporting and SQLite continue to aggregate the underlying payments. The PostgreSQL load test compares both calculations at the organization, department, team and agent levels after each workload. Recovery checks recompute all daily amounts from the payment and transaction tables.

For deployment, stop writers, back up the database, apply Alembic through `0019_transaction_scope` as schema owner, then reapply runtime grants. Allow time for one full scan during backfill. Verify a paused recovery snapshot before re-enabling writes. Never bulk load, truncate or rewrite source records outside the supported migration and restore paths.
