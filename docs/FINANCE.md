# Financial reconciliation in test mode

Use **Operations → Financial reconciliation** as an administrator to inspect a payment by request ID and download its JSON history. All amounts are integer INR paise. The journal tracks operational exposure. It cannot issue payments or refunds, prove bank settlement, or establish the authenticity of an uploaded statement. Keep Razorpay in test mode.

## How to read a position

Each transfer has one debit and one equal credit. A debit increases that bucket and a credit decreases it. The signed available balance is the change attributable to this request. It is neither a wallet balance nor remaining policy capacity.

| Event | Debit | Credit |
| --- | --- | --- |
| Pending reservation | reserved | available |
| Failed, expired or cancelled reservation | available | reserved |
| Capture | captured | reserved |
| Mock completion | mock | reserved |
| Increase in confirmed cumulative refunds | refunded | captured |

Payment triggers post in the transaction that changes the payment. Processing, created and unknown keep funds reserved. Moving between those states makes no entry. Shadow and replay decisions without payments have no financial effect. Refunds reduce net capture while gross budget consumption stays unchanged.

## Operator procedure

1. Compare a trusted test order statement with the payment. Normalize to a single order, original gross amount and cumulative refunds. Exclude fees and payouts. Use a stable unique source line ID. Never include secrets or customer data in identifiers.
2. Submit one line to `POST /finance/statements` with an administrator credential. Use the usual API prefix for the deployment.

```json
{
  "line_id": "batch1_row1",
  "request_id": "req1",
  "order_id": "order_Abc",
  "currency": "INR",
  "gross_paise": 2929,
  "refunded_paise": 101
}
```

3. Check the returned **status** even on HTTP 200. A matched line in this example leaves 2828 paise captured if the original capture was 2929 paise. Submitting the same total again adds zero. Replaying a line ID returns its original result. Changed content under that ID gets HTTP 409.
4. Check `GET /finance/statements?discrepancies=true`. Unmatched lines open critical Operations incidents and move no money. Investigate missing payments, incorrect identifiers, amount differences, incomplete captures, refund regressions and excess refunds against source evidence. Submit corrected evidence with a new ID. Document the reason when resolving the incident. Resolution preserves the original line. If a matched total was overstated, stop imports and escalate for controlled accounting correction. There is no automatic reversal.
5. Review `GET /finance/payments/{request_id}` for missing evidence and internal differences. For unknown dispatches, keep the reservation and verify the original order in the test provider before calling `POST /payments/{request_id}/reconcile` with its order_id. Never retry creation to clear uncertainty. For ledger or transaction differences, freeze affected processing, preserve evidence and compare with backups before resuming.

## Evidence and limits

`GET /finance/audit/{request_id}` returns a locked snapshot with position, transfers and statement history. Protect downloaded copies using your organization's financial retention and access rules. HTTP 413 means the export exceeded 500 transfers or 100 statements. For larger histories use the following endpoints with an optional request_id filter.

- `GET /finance/journal` orders by ascending ID. Pass next_after as after.
- `GET /finance/statements` orders by descending line ID. Pass next_before as before.

Stop when the cursor is null. Pages are independent reads. For a consistent multi-page export quiesce writers first, since new IDs can appear behind the cursor. The scanner compares stored evidence. Administrators still supply the test order statements.

## Automatic checks

Each operations monitor cycle checks up to 200 payments in request ID order. Replicas share the monitor lock and a database checkpoint. Each page reads transaction amounts, payment states, matched statement totals and journal balances in one SQL snapshot. Checkpoint updates, incident changes and queued alerts commit together. A failed page retries from the last committed cursor. Delivery of already queued alerts continues if the scan fails.

At the start of a pass the scanner saves the highest request ID. New requests outside that range or behind the cursor are picked up on a later pass. This is a rolling check across existing payment records. It does not search for deleted payments, fetch provider data, dispatch orders, change balances or restore spending capacity.

- A **ledger_integrity** incident is critical. Freeze affected processing and compare the audit with original evidence before making corrections.
- A **statement_overdue** incident is a warning. It opens when a captured payment has no matched line 24 hours after its first journal debit to captured. For migrated captures the clock starts at the opening entry. Check the test order, then submit the verified line. A rejected line does not satisfy the check.
- Repeated scans of an active condition do not generate duplicate notifications. A later clean scan clears the condition for that payment. An administrator must still resolve the case with a reason. Unknown dispatches remain under the existing unknown-payment monitor.

Refresh Operations or read the administrator-only `GET /ops/summary` field `finance_scan`. Null means no page has committed. The counts cover the current or most recently completed pass. Each affected payment counts once even if both checks fire. Last completion can refer to an earlier pass while the next one is running.

Investigate a missing checkpoint after startup, a stalled monitor (no progress for three monitor intervals plus 60 seconds) or a full pass overdue by 24 hours. Check service logs, database grants, lock contention and scan capacity. The default 30-second interval allows at most 576,000 payments per day per continuously running replica before processing overhead. Measure actual completion times and adjust the monitor interval or capacity before exceeding a day. Detection latency includes time to revisit a payment. These indicators require refreshing Operations.

## Upgrade

Drain API and worker writers. Back up and verify restore, migrate through Alembic revision `0015_delivery_receipts` as the schema owner, then reapply restricted runtime grants before restarting. Resolve invalid legacy states or amounts against original evidence if migration stops. Compare opening entries with current reserved, mock and captured exposure. Already released positions start at zero. Prior transitions and refund history cannot be inferred from current state.

Use PostgreSQL with a trusted schema owner and a separate restricted runtime role. Verify the first full scan completes in Operations, make a test reservation, cancel it and confirm both journal rows and zero balances. The runtime can read the journal and append statements. Database owners retain elevated privileges. Keep independent backups. SQLite is for local development. Roll back by stopping writers and restoring a reconciled backup with the corresponding application version, accounting for any activity since backup.

## Delivery evidence for test purchases

Capture and fulfillment are separate facts. A captured order with a registered merchant starts as `awaiting_receipt`. Review the supplier record and independently confirm the complete goods or credits arrived for the intended recipient. Compare merchant, order and original gross INR amount with the purchase. For partial, disputed or uncertain delivery, leave the receipt unrecorded and open a manual Operations case. Never purchase again to clear a missing receipt.

Keep the original document in approved storage under the organization's retention policy. Assign a globally unique pseudonymous receipt ID and compute the lowercase SHA-256 digest of the original bytes. An administrator can submit the following shape to `POST /finance/receipts`. Replace every example value with verified data.

```json
{
  "receipt_id": "supplier1_receipt42",
  "request_id": "req1",
  "order_id": "order_Abc",
  "merchant_id": "mid_123",
  "currency": "INR",
  "gross_paise": 2929,
  "outcome": "delivered",
  "evidence_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

The service records the authenticated actor and server time. Exact retries return the original record. A conflicting receipt, reused evidence, inconsistent journal, mismatched binding or fully refunded purchase without a prior attestation returns HTTP 409. The runtime cannot edit or delete receipts. Escalate recording mistakes for controlled correction. Receipts never change payment state, issue refunds, restore budget or satisfy statement requirements.

The payment position includes `fulfillment`. The audit export includes the receipt metadata. In Operations, inspect the request and select an original file up to 10 MiB to compare its fingerprint locally. Matching bytes do not establish authenticity or physical delivery. This workflow relies on administrator attestation and does not contact a supplier.

- After 24 hours from the capture or opening entry, the next scan flags missing evidence as `delivery_overdue`. This includes legacy `merchant_unbound` captures, which require manual investigation. A name alone cannot establish merchant identity.
- A full matched refund with a consistent ledger removes the outstanding receipt requirement. A later refund preserves previously attested history. A partial refund alone leaves delivery outstanding.
- A receipt that disagrees with the stored order, merchant, gross amount or capture state raises a critical `receipt_mismatch`. Inspect the audit before resolving. As with other monitored cases, clearance of a condition still requires human case resolution.
