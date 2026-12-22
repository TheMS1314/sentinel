# SENTINEL Python SDK

Use this synchronous client from a trusted agent service running Python 3.11 or later. From the repository root, install with `python -m pip install ./sdk/python`. This preview is distributed from source.

## Before the first request

1. Have the owner configure an active agent policy and register the merchant for that owner. For a managed team, have an administrator publish the shared budget.
2. Issue an agent-scoped credential. Keep it in a secret manager outside prompts, browser code and logs. Inject it into the process as SENTINEL_API_KEY.
3. Set SENTINEL_API_URL to the HTTPS API root including any proxy prefix, for example `https://sentinel.example/api`. Direct local development can use `http://127.0.0.1:8000`.
4. Persist a globally unique request ID with the exact purchase before delivery. Reuse both across restarts. Use a separate ID for each new purchase. Start with a sandbox merchant and test credentials. Evaluation can trigger payment dispatch.

```python
import os
from sentinel_sdk import APIError, Client, OutcomeUnknown, Purchase

purchase = Purchase(
    request_id=os.environ["ORDER_REQUEST_ID"],
    agent_id=os.environ["SENTINEL_AGENT_ID"],
    merchant_id=os.environ["SENTINEL_MERCHANT_ID"],
    amount_paise=29999,  # INR 299.99
    stated_intent="Buy weekly groceries under budget",
)

with Client(os.environ["SENTINEL_API_URL"],
            api_key=os.environ["SENTINEL_API_KEY"]) as client:
    try:
        decision = client.evaluate(purchase)
    except OutcomeUnknown as exc:
        print("Reconcile before proceeding", exc.request_id)
    except APIError as exc:
        print("Stop and investigate", exc.status_code, exc.request_id)
    else:
        print(decision.verdict, decision.request_id, decision.policy_version)
```

## Interpreting outcomes

- APPROVE means authorized. SENTINEL manages dispatch. Check settlement separately and never initiate another payment based on this response.
- HOLD means await authorized review. BLOCK means stop. Replaying an ID returns the original decision and is unsuitable for polling settlement or review status.
- OutcomeUnknown means a request may have committed. Preserve the original record and reconcile by ID. If redelivering, use the identical purchase.
- APIError includes the HTTP status and ID. Check credentials on 401/403, compare the stored payload on 409 and check input on 422. Respect rate limits on 429. Validation failures before delivery raise Pydantic ValidationError.

Reuse a client per credential. Each evaluation defaults to two retries with randomized exponential backoff for transport errors and HTTP 408, 429, 502, 503 and 504. Numeric Retry-After values up to five seconds are honored. Longer or unsupported values stop automatic retries. Set retries to 0–3 and timeout to 0–120 seconds exclusive of zero. Timeout applies per HTTP operation. Budget for retries and backoff when setting your service deadline. Redirects and environment proxies are disabled.

## Verification

From the repository root with backend development dependencies installed, run `python -m pytest backend/tests/test_agent_sdk.py -q`. Use a disposable PostgreSQL database ending in _test via SENTINEL_TEST_DATABASE_URL for integration testing. The lost-response case suppresses payment dispatch.
