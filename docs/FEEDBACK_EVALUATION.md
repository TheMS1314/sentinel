# Review feedback and offline evaluation

A reviewer override is a business decision, not automatically an independent training label. `/feedback/cases` exports scoped candidates with original policy/request, trusted event time, reviewer, immutable identity/assessment snapshots and `requires_history_review=true`. The harness rejects uncurated exports. No export, calibration proposal or evaluation changes production policy, credentials, score weights or model behavior.

For an independent assessment across approvals, holds and blocks, use [blind decision review](BLIND_REVIEW.md). The limited evidence in those packets cannot satisfy this replay workflow’s history review requirement.

## Curation

An independent curator supplies a JSON array with one record per selected candidate:

```json
{
  "case_id": "review_REQUEST_ID",
  "verdict": "APPROVE",
  "curator": "INDEPENDENT_CURATOR",
  "rationale": "Evidence and context supporting the adjudicated label",
  "reviewed_at": "2026-11-17T09:00:00+00:00",
  "history_reviewed": true,
  "context_reviewed": true,
  "history_records": []
}
```

The curator must differ from the original reviewer. An explicit empty history list asserts that the case has no relevant history; it is not an automatic assumption. For each prior event, `history_records` carries its full transaction `request`, original `verdict`, optional `human_override`, observed `payment_state` and optional UTC `budget_day`. States must reflect the ledger as observed before the target event. The tool checks same-agent/unique/past chronology and authorization consistency. Curation still depends on a human checking completeness and correctness; validation cannot establish that evidence was truthful or representative.

```sh
PYTHONPATH=backend python -m app.eval.feedback_curation curate --exports PRIVATE_EXPORT.json --labels PRIVATE_LABELS.json --cutoff 2026-11-01T00:00:00+00:00 --output-dir artifacts/curated
PYTHONPATH=backend python -m app.eval.feedback_experiment --curated-dir artifacts/curated --output-dir artifacts/feedback-experiment --require-live
```

Without `--require-live`, the experiment forces mock reasoning even when provider credentials are configured. Use `--require-live` only with cases approved for that external provider. Each live run must contain at least one completed live model decision in each split and retrieval mode. Missing credentials, mock decisions, and provider failures that fall back to HOLD fail that run. Split membership uses trusted source event time and both splits must contain reviewed cases. Independent adjudication is recorded with source/label hashes and curator/time metadata. Curated files and reports contain private request/case data and are written with owner-only permissions. Keep them out of the public repository.

## Replay scope and experiments

The isolated harness replays **recorded ledger states**, including unknown reservations and human-approved holds, rather than re-deciding historical payments using the current policy. Operator identity snapshots are restored only inside a private disposable SQLite directory; no snapshot import is accepted by production APIs. Payments are always mocked in evaluations, even with live reasoning enabled. Each case has a distinct agent namespace and no future-history access.

Supported feedback replay covers single-agent policy/ledger/behavioral/semantic decisions and operator merchant identities. Summarized commercial enrichment, local vendor/threat evidence or triggered multi-agent correlations cannot reconstruct complete historical inputs. Such candidates are rejected for separate scenario reconstruction instead of being given invented history or clean evidence. Keep those cases for human investigation and explicit scenario tests; do not claim the feedback dataset covers them. The curation workflow validates a reviewed scenario; it does not certify a lossless replay of all production state.

The experiment runs chronological calibration/test splits in separate processes with retrieval enabled and disabled. It records dataset hashes, software revision/dirty state, prompt version, model, runtime mode, classification metrics, unsafe approvals and unnecessary holds. It then produces a **detector threshold proposal** chosen only from calibration data and reports it on the held-out split. Missing risk scores are excluded explicitly, never replaced with zero. The 10:1 error cost is illustrative, not an empirically established business cost. A composite score is not a probability; this does not establish probability calibration. No threshold is automatically applied. Compare proposals only under matching model/prompt/runtime settings.

The checked-in tests use constructed cases to verify chronology, independent adjudication, replay, leakage rejection and ablation orchestration. Representative adjudicated data, blinded review, suitable sample sizes, real class prevalence and repeated live-model evaluations remain external requirements. No synthetic result establishes real fraud accuracy or safe production thresholds.

The proposal reports the count of eligible scored approvals and restrictions for each split. The unsafe approval rate divides unsafe approvals by eligible restrictions. The unnecessary hold rate divides unnecessary holds by eligible approvals. A missing class is reported with a null rate, so a single-class split cannot imply zero errors for a class it never observed.

Each detailed report records how many evaluated cases used a valid live or mock model response, fell back after a model error, or needed no model. The configured model name describes the runtime settings. The case counts show which pathways the evaluation actually exercised.

Private JSON reports are now encoded before touching an existing output, written to an owner-only temporary file, flushed, and atomically replaced. Permissions are restrictive before any private bytes are written. Failed serialization/replacement retains the prior report, temporary files are removed, and a symlink at the final output path is replaced without overwriting its target. This applies to curation, experiments, evaluation reports and integration-probe artifacts.

## Measuring decision quality

Use independent labels for a held-out period and choose error limits before opening the results. The evaluator checks for unique case IDs and known verdicts before calling a model. Each detailed report and each split in the retrieval comparison includes `decision_quality`. These measures cover all target decisions, including cases without a behavioral score. The separate threshold proposal uses only scored cases.

| Measure | Error | Eligible labels |
|---|---|---|
| `unsafe_approvals` | APPROVE | HOLD or BLOCK |
| `bypassed_holds` | APPROVE | HOLD |
| `approved_blocks` | APPROVE | BLOCK |
| `unnecessary_restrictions` | HOLD or BLOCK | APPROVE |
| `unnecessary_holds` | HOLD | APPROVE |
| `unnecessary_blocks` | BLOCK | APPROVE |

Each measure includes `errors`, `eligible`, the observed `rate` and a two-sided 95% Wilson score interval in `wilson_95`. Missing classes produce null rates and intervals. The sums `error_paise` and `eligible_paise` describe requested amounts in integer paise. They cannot establish actual loss or savings. The rows overlap. A HOLD instead of a BLOCK still appears in the confusion matrix, even though neither verdict authorizes payment.

For a reproducible offline exercise, run this from the repository root with the development environment activated. Both limits are illustrative. The hard dataset intentionally fails these limits.

```sh
PYTHONPATH=backend OPENROUTER_API_KEY='' ANTHROPIC_API_KEY='' SENTINEL_EVAL_REQUIRE_LIVE=0 \
  python -m app.eval.eval_harness backend/data/hard_dataset.json \
  --max-unsafe-upper 0.05 --max-friction-upper 0.10 \
  --output artifacts/hard-quality.json
```

Each optional flag compares the **upper endpoint** of its interval to a proportion between zero and one, inclusive. The first covers unsafe approvals and the second covers unnecessary restrictions. The CLI saves the private report, including `quality_checks`, before exiting with code 2 if a requested check has status `above_limit` or `no_data`. Without limits it reports the measurements without enforcing them. No flag alters a payment or deploys a policy.

Zero unsafe approvals among ten eligible cases gives an upper endpoint of about 27.75%. With zero errors it takes at least 73 eligible cases to reach a 5% upper endpoint. This calculation assumes independent observations from a stable population. Correlated agents, repeated merchants and selective labeling can invalidate that assumption. Synthetic examples exercise the software only. To assess deployment quality, sample across approvals, holds and blocks, include independently verified outcomes, and keep calibration separate from the final evaluation. A dataset drawn only from reviewed holds cannot establish population error rates.
