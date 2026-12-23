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

Stop when the cursor is null. Pages are independent reads. For a consistent multi-page export quiesce writers first, since new IDs can appear behind the cursor. Missing statements are evaluated on inspection. This is an operator-driven comparison without a scheduled provider feed.

## Upgrade

Drain API and worker writers. Back up and verify restore, migrate through Alembic revision `0013_ledger` as the schema owner, then reapply restricted runtime grants before restarting. Resolve invalid legacy states or amounts against original evidence if migration stops. Compare opening entries with current reserved, mock and captured exposure. Already released positions start at zero. Prior transitions and refund history cannot be inferred from current state.

Use PostgreSQL with a trusted schema owner and a separate restricted runtime role. Verify startup checks, make a test reservation, cancel it and confirm both journal rows and zero balances. The runtime can read the journal and append statements. Database owners retain elevated privileges. Keep independent backups. SQLite is for local development. Roll back by stopping writers and restoring a reconciled backup with the corresponding application version, accounting for any activity since backup.
