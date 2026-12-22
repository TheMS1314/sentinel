# Independent team approvals

This opt-in control applies to managed teams with database-backed credentials. Teams without approval rules keep their existing review flow. Separate credentials must represent separate people. SENTINEL checks subject IDs and roles. It cannot detect one person controlling multiple accounts. Keep budget publication and administrator credentials under separate operational control.

## Enable a pilot

1. Drain API and queue writers before applying Alembic revision `0011_approval_workflow`. Upgrade every API and worker together. An older writer cannot enforce the new approval rules. Keep a reviewed backup for recovery.
2. Provision a scoped reviewer and a separate owner. For purchases submitted by an owner, another owner must be available for the second step. Provision independent administrators for escalation.
3. In **Access → Organizations and teams → Open budget**, choose **Reviewer and owner thresholds** on a team. Amounts in the UI are rupees. Publish the full plan after reviewing the assignments.
4. Test below, at and above both thresholds in the sandbox. Verify that the first of two approvals leaves no payment record. Confirm reviewer rotation prevents completion. Keep real payment credentials disabled.

For API configuration, follow [budget publication](BUDGETS.md). Include this property on the team's allocation, alongside department, limit and per_agent. The API uses integer paise.

```json
{
  "approvals": {
    "review_from": 50000,
    "dual_from": 150000,
    "escalate_minutes": 30,
    "expire_minutes": 60
  }
}
```

| Amount | Result if all other checks pass |
| --- | --- |
| Below ₹500 | Automatic approval remains possible |
| ₹500 to ₹1,499.99 | One team reviewer |
| ₹1,500 or more | Team reviewer followed by a different team owner |

Both thresholds are inclusive. Zero applies from the smallest purchase. Existing risk holds also require an independent reviewer even below the first threshold. Hard blocks stand. A publication that omits previously configured rules fails with 409. Use explicit null to disable them. A pending approval whose terms differ from the current rules, policy ID or merchant version cannot proceed. Close it with BLOCK and reassess the purchase under a fresh request ID after verifying no payment exists.

## Review and reconciliation

Use the existing transaction feed or GET `/transactions?verdict=HOLD`. For unresolved governed holds, approval contains counts, next role and UTC deadlines. The server checks deadlines against the database clock on each vote. Refresh the feed for current status. At escalation only independent administrators can complete remaining steps. Two outstanding votes still require two distinct administrators. Escalation changes routing on access. It sends no notification. Expiry prevents approval and leaves the hold available for a blocking resolution.

POST `/holds/{request_id}/resolve` with human_verdict APPROVE or BLOCK and a reason. The submitting subject cannot vote. A scoped reviewer, owner or administrator other than the submitter can block. A first vote on a two-step hold returns status `awaiting_second_approval`. No funds are reserved until the final vote passes current policy, risk and budget checks. A concurrent purchase may exhaust capacity before then. Dispatch also checks the workflow deadline and participant credentials. Reconcile guarded pending payments separately from expired, unreserved holds.

GET `/holds/{request_id}/history` returns the original terms, maker, ordered votes, reasons, credential versions and final resolution to scoped human review roles. Agent credentials cannot read this endpoint. After a lost response, inspect history before retrying. A recorded vote cannot be repeated to satisfy the next step. Approval is authorization only. Confirm settlement using payment records.
