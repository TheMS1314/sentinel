# Approval notifications

SENTINEL can send managed-team approval events to a signed JSON webhook and a Slack-compatible incoming webhook. Both are off by default. Each configured destination receives events for **all teams in the deployment**. Use a trusted internal receiver and opaque request IDs. Do not point a shared deployment at an individual customer's channel.

## Rollout

1. Drain old writers and take a backup. Apply Alembic revision `0012_approval_events`, then rerun database provisioning. This also grants the restricted runtime role permission to persist the approval workflow on decisions. Upgrade all replicas together.
2. Configure the same environment on every writer and worker. Keep webhook URLs, tokens and signing material in the deployment secret store. Set an outbound network policy allowing only trusted endpoints. Use an isolated receiver for restore drills.
3. Enable [independent approvals](APPROVALS.md) on a test team. Submit a sandbox request requiring two votes. In **Operations → Approval notifications**, check the requested event and the two scheduled timers. Cast the first vote, then block the hold. Check that the two timers are cancelled. No payment is needed for this test.
4. For rollback, stop all producers and consumers before restoring a backup. Reconcile deliveries against the receiver's retained event IDs. Disabling destinations stops new outbound records. Re-enabling the same endpoint resumes its pending backlog. No automatic backfill occurs for periods with notifications disabled.

| Variable | Use |
| --- | --- |
| SENTINEL_APPROVAL_WEBHOOK_URL | Optional HTTPS URL for the JSON receiver |
| SENTINEL_APPROVAL_SLACK_URL | Optional HTTPS URL for a private text channel |
| SENTINEL_APPROVAL_ALLOWED_HOSTS | Comma-separated exact hostnames without ports |
| SENTINEL_APPROVAL_SIGNING_SECRET | Required with either destination. Use at least 32 random characters, distinct from operational alert credentials |
| SENTINEL_APPROVAL_CA_BUNDLE | Optional path to a trusted CA file |

Changing the URL, including its path or token, leaves older events disconnected. The service never forwards them to the replacement. Drain before rotation or restore the previous destination to reconcile its backlog. Coordinate signing key rotation with the receiver. Each attempt uses the current signing key.

## Contract

The approval transaction writes delivery records atomically. Separate workers poll each configured channel every second when idle. Slow receivers do not hold the purchase transaction open. Requests are HTTPS POSTs with redirects and environment proxies disabled. A 2xx response acknowledges receipt. Delivery can be duplicated and events can arrive out of order.

The JSON body contains schema_version (1), event_id, type, request_id, effective_at, expires_at and required (number of votes). Times are UTC. The Slack-compatible body contains only text with the event type, request ID and event ID. Neither body includes amount, merchant, reviewer identity, reason or intent.

- approval.requested records the initial hold.
- approval.first_vote records a non-final approval.
- approval.escalated and approval.expired are scheduled at the workflow deadlines. A final decision cancels outstanding timers. An HTTP request already in flight may still arrive.
- approval.approved and approval.blocked record final human authorization outcomes. Neither establishes settlement.

Verify X-Sentinel-Signature as a lowercase hexadecimal HMAC-SHA256 over the exact received body bytes with the configured secret. Use constant-time comparison. For JSON, require the signed event_id to match X-Sentinel-Event-Id. Persist that ID with the receiver's work in one transaction before returning 2xx. Retain deduplication records across retries, restores and manual redelivery. The signature alone does not establish freshness. Check current hold history before acting on delayed notifications. Treat Slack messages as informational.

## Failure handling

Delivery attempts have a 30-second claim lease, a three-second connection timeout and a five-second read timeout. Failed attempts back off for 15, 30, 60 and 120 seconds. After five attempts the event enters the failed queue. Worker crashes may leave a processing row until lease recovery. An expired claim cannot overwrite a newer result.

Administrators can filter the latest 100 rows by state in Operations, inspect attempt history, and retry a failed event with a reason. Pending counts include scheduled timers. Refresh to see current state. Retry preserves the event ID and payload and resets the attempt count. Check receiver logs for prior acceptance before retrying.

- GET /ops/approval-events accepts state and request_id filters. Counts cover all states for the selected request or deployment.
- GET /ops/approval-events/{event_id} returns up to 100 recent completion and retry records.
- POST /ops/approval-events/{event_id}/retry accepts a JSON object with a nonempty reason. Disconnected or nonfailed rows return 409.

Delivery records and audit history have no automatic purge. Plan retention and capacity before sustained production use. A successful webhook response does not prove a person has read the notification.
