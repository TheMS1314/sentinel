# Independent review of recorded risk

A trusted operator can request a second assessment of one recorded purchase from OpenAI and Anthropic. Both clients get the same fixed prompt and the same limited signals. Each receives only its own credentials. Neither sees the other answer or the original verdict. Calls run sequentially, with no retries, redirects, tools or automatic fallback. Different providers can still make correlated mistakes.

The job is advisory. It reads historical data, records results locally and has no path to authorize, capture, dispatch or change a hold. It does not run inside a payment transaction. Use a read-only database role and a dedicated operator environment. The owner filter checks the stored policy and agent binding. It does not authenticate the caller.

## Try the offline checks

Run from the repository root with the backend development requirements installed.

```sh
python -m pytest -q backend/tests/test_dual_review.py
```

Tests use synthetic transactions and mock HTTP responses, including conflicting votes, partial failures, wrong owners and competing spend reservations.

## Configure a spending envelope

Copy [the sample plan](../backend/examples/dual-review.json) to a private configuration file. Its model placeholders and rates illustrate the arithmetic. Check model availability and pricing before use. Choose a text-only OpenAI Chat Completions model and an Anthropic Messages model. Use distinct model IDs and dedicated keys. The plan requires positive integer rates in USD per million tokens, equivalent to microdollars per token. Round each price up and include any surcharge in the rate.

The job reserves 2,048 input tokens and caps output at 256 tokens **per model**. The fixed prompt contains only numeric scores, flags and a bounded threat status. It excludes raw evidence, merchant names, domains, purchase text, amounts, identifiers and credentials. The input allowance includes room for message formatting. An unexpected usage count invalidates that response. Provider accounting and tokenization can vary. Configure provider-side spending limits as well.

For the sample plan, the two reservations cost 15,360 and 30,720 microdollars, or $0.04608 combined. The $0.05 per-review cap admits the pair. A $1 monthly cap admits 21 pairs. No request goes out when either cap would be exceeded. These limits bound reservations at configured rates. They cannot guarantee the final invoice.

One persistent SQLite file serializes access for all owners on a single host. Use the same private path and plan across all invocations. Each request ID can be reserved only once across all months. Both reservations commit in one transaction before any network access. The full amount counts in the UTC month of reservation, including failed calls, partial responses and crashes. Unused tokens are not credited back. A null result means the reservation may have been interrupted. Check provider billing before investigating. Changing or deleting the store defeats the limits.

## Request a live review

From the backend directory, set `SENTINEL_DATABASE_URL`, `SENTINEL_REVIEW_OPENAI_KEY` and `SENTINEL_REVIEW_ANTHROPIC_KEY` via a secrets manager. Restrict the store directory to the operator. Only use this command for a recorded request whose derived signals may be disclosed to both providers. It can incur charges.

```sh
python -m app.ops.dual_review --live --owner OWNER --request-id REQUEST \
  --plan /etc/sentinel/review.json --store /var/lib/sentinel-review/budget.sqlite
```

The two permitted calls use a 20-second network inactivity timeout. Each provider must return a single complete LOW, REVIEW or HIGH answer with valid token counts. Disagreement, a REVIEW vote or unavailable results require manual review. Incomplete pairs exit nonzero. Two HIGH votes flag a concern. Two LOW votes qualify for low-risk consensus only when local checks permit it and the required historical signals are present. Even agreement is not proof of safety. Review the original evidence and current controls independently.

The private `dual_reviews` table stores request ID, owner, month, plan, reserved amount and result. Inspect it for audit and enforce local retention controls. The raw responses and keys are never recorded there.
