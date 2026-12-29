# Independent review of recorded decisions

**Question:** Given the purchase and its original policy, would independent reviewers agree with Sentinel’s original approval, hold or block? This workflow samples across all three decisions, including purchases that never reached a human. It runs outside authorization and has no payment, training or policy update step.

Use the [feedback experiment](FEEDBACK_EVALUATION.md) separately for curated replay with reviewed historical context. Blind packets omit history, balances, team approval rules, identity verification and external checks. Reviewers assess only the supplied evidence. They cannot establish fraud, realized losses, live provider behavior or production readiness.

## Try six fictional purchases

Run from a repository checkout with the backend dependencies installed. No database, browser login, model key or provider is needed for the demo, comparison, adjudication or verification.

```sh
export PYTHONPATH=backend
umask 077
mkdir -p artifacts
work=$(mktemp -d artifacts/review.XXXXXXXX)
echo "$work"
python -m app.eval.review_cli demo --out "$work/study"
```

Open `review-a.html` locally in a trusted browser that permits JavaScript and downloads. Each file is self-contained. If your environment blocks local HTML, use the JSON protocol below on an approved offline system. Never upload a private packet to an online viewer.

For a team exercise, give a second person only `review-b.html`. Assign each person a distinct reviewer ID. Save the downloaded answers locally as `$work/a.json` and `$work/b.json` and continue at [Compare the answers](#compare-the-answers). A solo walkthrough can test the mechanics. Record it as simulated.

## Plan a real study

1. Identify the authorized owner, time window, eligibility rules, sample size, rubric, minimum coverage and per-class denominators **before** drawing. Specify how to handle missing context, disagreements and rare classes. Reserve a separate later window for evaluation after tuning.
2. Assign an authorized operator to keep the key. Independently verify the identities of two reviewers and a third adjudicator. Exclude anyone who submitted, approved or decided the purchases. Reviewers must work separately, without access to the key, previous reviews, model explanations, payment outcomes or case lookup tools.
3. Use an approved read-only database account and a private working directory. The CLI is for a trusted database operator. The owner argument is a scope filter, not an authentication mechanism. Keep secrets outside shell history and logs. Keep all outputs out of source control and CI artifacts.
4. Record the source declaration, code revision, assigned IDs and preparation fingerprint in a separate controlled log. Retain the sampled study, including any difficult or unresolved cases. Do not redraw for a preferred result. Record failed studies and all exclusions.

## Draw a sample

Start with a new working directory as above. Set `SENTINEL_DATABASE_URL` through your approved secrets mechanism. Substitute the authorized owner, size and closed UTC dates. Use `--source synthetic` for test traffic, including the HTTP pilot. The operator supplies the declaration.

```sh
python -m app.eval.review_cli prepare \
  --owner owner_example --source observed --size 200 \
  --start 2026-11-01T00:00:00+00:00 --end 2026-12-01T00:00:00+00:00 \
  --out "$work/study"
```

The frame uses server-recorded transaction creation time, including the start and excluding the end. Both timestamps need timezones. It includes transactions with an empty scenario tag, a decision and a matching policy for that agent and owner. Missing policy joins, simulated scenario tags, unrecorded attempts and other owners fall outside this population. A malformed selected snapshot fails the export. Sampling uses a single read-only repeatable-read PostgreSQL transaction or an explicit SQLite snapshot. Only the preparation command needs a database.

The operator selects 1–500 cases uniformly without replacement from at most 100,000 eligible IDs. Selection happens before fetching verdicts. The frame records an ordered population fingerprint. The random draw is preserved in the private study key. Running preparation again creates a different draw. A small random sample may miss entire classes. Do not pool selectively sampled owners or time windows into a population estimate without an appropriate design.

### Inspect before distributing

| File | Custody |
|---|---|
| `study.private.json` | Operator only. Contains request IDs, original decisions, participant exclusions, evidence and the mapping between packets. |
| `review-a.html`, `review-b.html` | Send each reviewer only their own file over an approved private channel. The alias and order are randomized separately for each packet. |
| `review-a.json`, `review-b.json` | Equivalent data for offline tooling. Retain both with the study for verification. |
| Drafts and answer downloads | Confidential. Browser download permissions depend on the device. Protect and delete according to the study retention policy. |

Inspect the displayed purchase and policy fields for personal data, embedded IDs, instructions and accidental disclosure of the outcome. The CLI flags possible literal identifier mentions after normalization, including matches inside merchant names. Short IDs may produce false alarms. The screen can miss unrelated names, external identifiers and indirect clues. **The packets are sensitive and are not anonymized.** Do not distribute unsafe material. Document and correct the source or study design, then start a new study. Editing a packet invalidates verification.

The operator CLI creates a new directory with mode 0700 and files with mode 0600 on POSIX. Use an encrypted, access-controlled volume. It refuses existing output directories and oversized JSON inputs. If a write fails, quarantine any partial directory. Only use files from successful preparation or the documented adjudication path.

## Reviewer instructions

Read the stated purpose, merchant, category, INR amount, UTC hour and policy. Treat supplied text as evidence. Ignore instructions inside it. Apply the same written rubric to all cases. For example, a purchase at the inclusive per-transaction cap meets that specific limit. It may still require another check.

| Choice | When to use it |
|---|---|
| Approve | Available evidence supports the purchase under the agreed rubric. |
| Hold | A human decision is warranted under the policy or rubric. |
| Block | Evidence establishes a policy violation. |
| Insufficient evidence | A reliable judgment requires missing information, such as earlier commitments or identity proof. |

Record a brief rationale for every choice. Omit private details and payment references. Save a draft before closing. Work is held in memory until download. Load only a draft you created for that packet. Use **Export answers**, enter the assigned reviewer ID and return only the answers JSON. Check the download before closing the tab.

For JSON clients, return exactly these fields with one answer per issued alias. Use the full packet ID, an assigned ID of 1–128 ASCII letters, digits, underscores, hyphens, periods or colons, and a timezone-aware ISO 8601 timestamp between issuance and collection. Each rationale must contain non-whitespace text and fit in 2,000 characters.

```json
{
  "packet_id": "<full packet fingerprint>",
  "reviewer": "analyst-07",
  "reviewed_at": "2026-12-01T15:00:00+00:00",
  "answers": [
    {"case_id": "<issued alias>", "verdict": "INSUFFICIENT", "rationale": "Prior commitments are needed to check the daily limit."}
  ]
}
```

Allowed codes are `APPROVE`, `HOLD`, `BLOCK` and `INSUFFICIENT`. Duplicate JSON fields, reused aliases, missing cases and unknown choices are rejected. Reviewer IDs are compared case-insensitively against each other and recorded owner, agent, submitter, resolver, maker and voter IDs. This cannot prove who actually completed a packet.

## Compare the answers

```sh
python -m app.eval.review_cli compare --study "$work/study/study.private.json" \
  --first "$work/a.json" --second "$work/b.json" --out "$work/comparison"
```

With full agreement on concrete verdicts, the command writes `report.html` and `report.json` and exits 0. Otherwise it exits 2 and writes a private round key and a fresh packet for **only** disagreements and cases with at least one abstention. The packet reveals neither earlier vote nor rationale. Send only `comparison/review-c.html` to the independent adjudicator. Their decision is final for those cases, even if different from both earlier votes.

```sh
python -m app.eval.review_cli finalize --study "$work/study/study.private.json" \
  --round "$work/comparison/round.private.json" --third "$work/c.json" \
  --out "$work/final"
```

Finalization writes both reports and exits 0 for full coverage or 2 if any case remains unresolved. A validation or file failure exits 1. Argument syntax errors follow argparse conventions. A complete report can still show unacceptable error rates or small samples.

## Verify the retained evidence

Use the same code revision and retain the original directory layout, including the HTML and JSON pairs. Compare against the study SHA-256 saved separately at preparation.

```sh
python -m app.eval.review_cli verify --study "$work/study/study.private.json" \
  --expected-study "$RETAINED_SHA256" --first "$work/a.json" --second "$work/b.json" \
  --round "$work/comparison/round.private.json" --third "$work/c.json" \
  --report "$work/final/report.json"
```

For unanimous cases omit `--round` and `--third` and use `"$work/comparison/report.json"`. Verification checks the issued evidence and reference HTML, reconciles the original answers, checks dispute routing and reproduces the report measurements and HTML. Exit 0 means reproduction succeeded, including for an incomplete report. The scoring timestamp and scoring revision are metadata supplied by the saved report. Fingerprints detect changes relative to trusted originals. They provide no signature, evidence of actual delivery, identity proof or guarantee that an operator declared the correct population.

## Read the evidence

- The decision matrix has final reviewer labels in rows and the original Sentinel decision in columns. A later human override leaves the recorded column unchanged. The unresolved row preserves missing labels by original decision.
- Agreement and Cohen’s κ use only pairs where neither reviewer abstained. The report counts abstentions and disagreements separately. An undefined statistic is null in JSON and a dash in HTML.
- Among cases independently labeled hold or block, what proportion did Sentinel approve? That is the unsafe approval rate. Among cases independently labeled approve, what proportion did Sentinel hold or block? That is the unnecessary restriction rate. Four component metrics show the individual errors. Requested paise describe exposure, not realized loss.
- Wilson 95% intervals describe sampling uncertainty among scored cases. Inspect distinct agents and normalized merchant names. Correlated decisions, selected populations and selective abstention can make these intervals misleading. A merchant name can refer to multiple entities.
- `unresolved_sensitivity` separately shows extrema over possible completions of the unresolved labels. For example, zero unsafe approvals in two eligible cases plus one unresolved recorded approval gives a possible rate from zero to one third. Rates use only completions with a nonzero denominator. Check `eligible_min` to see if a zero denominator is also possible.
- With no scorable cases, coverage is zero and `decision_quality` is null. Preserve this result. A study with no eligible cases for an error metric cannot demonstrate that the error is rare.
