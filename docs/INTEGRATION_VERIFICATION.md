# Opt-in provider contract verification

`app.ops.verify_integrations` reports each requested target as `verified`, `failed` or `blocked`; missing credentials or mock output never become a passing live check. Without `--execute`, it sends no request. Reports omit tokens, raw model output and licensed response bodies. Source revision/dirty state and runtime mode are retained.

Run the command below without `--execute` to inspect input readiness. The private report lists missing or invalid environment variable names and whether the required inputs are present. All targets stay `blocked` in this mode until an explicit contract run can verify them.

```sh
PYTHONPATH=backend python -m app.ops.verify_integrations --execute --targets model,razorpay_test,recorded_future,riskrecon --output artifacts/integration-contracts.json
```

This may consume bounded model tokens and create one INR1 **Razorpay TEST order**. It never captures money or accepts live payment keys. A timeout/unknown order is a failed check requiring sandbox reconciliation before retrying, not proof nothing happened. A successful order/create/fetch probe does not verify customer checkout, capture, webhook delivery, refund behavior or real settlement.

| Target | Configuration | Successful contract proves |
|---|---|---|
| `model` | `LLM_PROVIDER`, explicit `LLM_MODEL`, matching `OPENROUTER_API_KEY` or `ANTHROPIC_API_KEY` | A real provider returned the strict synthetic structured-output schema; no accuracy claim |
| `razorpay_test` | `RAZORPAY_KEY_ID` beginning `rzp_test_`, `RAZORPAY_KEY_SECRET` | One test order was created and fetched with matching receipt, request metadata, amount and currency |
| `recorded_future` | `RECORDED_FUTURE_API_TOKEN`, authorized `SENTINEL_PROBE_DOMAIN_ID` such as `idn:domain.example` | Licensed read passed entity/schema/source-age checks |
| `riskrecon` | `RISKRECON_API_TOKEN`, authorized `SENTINEL_PROBE_RISKRECON_TOE` | Sandbox portfolio-member read passed schema/source-age checks |

Supply credentials through the runtime secret manager, not CLI arguments or public files. Use a synthetic/approved probe domain or TOE; enrichment discloses the entity to the selected service.

## Payment validation

The GitHub Actions workflow in `.github/workflows/integration-contracts.yml` reads `RAZORPAY_TEST_KEY_ID` and `RAZORPAY_TEST_KEY_SECRET` from repository secrets. Dispatch it with only `targets=razorpay_test` for the bounded provider test. Read the redacted artifact even when the job fails. Missing inputs leave the probe blocked. Application startup or gateway creation with a partial credential pair fails closed. A test credential pair requires the SDK.

Run the separate offline suite from the repository root with the backend development dependencies installed.

```sh
python -m pytest -q backend/tests/test_payment_transport.py backend/tests/test_finance.py
```

The transport suite uses the installed Razorpay SDK and synthetic credentials against a loopback HTTP fixture. It checks one POST per order, refuses redirects and exercises an ambiguous disconnect after the fixture accepts the order. Admin reconciliation fetches by reference, rejects mismatched amounts and cannot downgrade a captured payment. The test delivers a signed synthetic capture twice and imports a cumulative partial refund twice. It verifies the resulting ledger through the finance API.

A passing loopback suite demonstrates local behavior only. The test fixture does not verify provider availability, actual TLS, live checkout, acquiring-bank capture, delivery by Razorpay or external settlement. Never retry an ambiguous creation automatically. Reconcile against the provider's sandbox first.

The Razorpay TEST probe binds both the request and a synthetic merchant in the order notes. A fresh fetch must still show a created order, INR 1 due, zero paid and zero attempts. A failed fetch retains a hash of the order reference and the failure phase. Check the sandbox before another creation attempt. Ordinary reconciliation still accepts attempted and fully paid orders. The no-capture assertions apply only to this new-order probe.

## Interactive ₹1 capture and signed retry

Use a dedicated Razorpay Test Mode account with synthetic customer details. The order-only Actions job above cannot authorize a payment. This separate drill requires a person to complete Checkout. It uses Python 3.10 or later with only the standard library.

1. From the repository root, build the helper with `python3 scripts/package_razorpay_drill.py sentinel-test.pyz`. Inspect the two bundled Python modules before use. Start it in a private terminal with `python3 sentinel-test.pyz`. Supply your Test key ID and secret only at the hidden prompts. The API host is fixed and live key IDs are refused.
2. Forward a temporary, publicly reachable HTTPS endpoint to **only** `127.0.0.1:8766`. For example, on a test-only machine with Cloudflare Tunnel installed, run `cloudflared tunnel --url http://127.0.0.1:8766`. The tunnel operator handles incoming webhook data. Use an approved endpoint and avoid customer data. The local checkout uses a separate random port. Never forward it.
3. In the Test dashboard, add a webhook at the HTTPS origin plus the printed random path. Enter the generated one-use secret and select only `payment.captured`. Never use an API key as the webhook secret. Leave both processes running.
4. Press Return in the helper. Complete one INR 1 test payment in the browser using simulated netbanking success. Return to the terminal and press Return. The helper fetches payments for its own order. It sends at most one capture POST for an authorized, matching payment. If Razorpay has already captured it, the helper records automatic capture. Independent reads must confirm the captured payment and fully paid order. If interrupted or ambiguous, reconcile in the dashboard before doing anything else. Do not retry a capture blindly.
5. The listener verifies the signature on the unmodified body using the API's validator, checks the order and amount, commits a receipt to temporary SQLite storage, then deliberately returns HTTP 503. A delivery with the same signed bytes and event ID is acknowledged after reopening the database. The helper checks the payment ID against the API. An unrelated, altered or missing retry cannot pass. The wait is bounded at 20 minutes. A timeout leaves retry verification incomplete.
6. Remove the webhook, stop the tunnel and clear the terminal. Share only the redacted `sentinel-test-result-*.json` if needed. A local result is operator-supplied evidence. It does not prove delivery to a deployed Sentinel service. The separate API tests cover early arrival, duplicate processing and exactly one ledger capture. No live payment, settlement, refund or external fulfillment is part of this drill.

See [capture requirements](https://razorpay.com/docs/api/payments/capture/) and [webhook validation](https://razorpay.com/docs/webhooks/validate-test/).
