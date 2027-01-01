# Engineering council

Use this offline tool to choose between engineering experiments. It has no database connection, payment authority or action executor. A recommendation needs engineering review. Existing release gates remain authoritative.

## Run

With the backend dependencies installed, run from the repository root. Supply a local JSON case. For a new model session, use a model you already have installed on a trusted local Ollama server. Use sanitized, non-sensitive evidence. The client posts case data and subsequent replies to the loopback Ollama endpoint. Verify the server and model stay local before use.

```sh
PYTHONPATH=backend python -m app.agents.council case.json --model YOUR_LOCAL_MODEL > review.json
PYTHONPATH=backend python -m app.agents.council case.json --replay review.json > replay.json
```

For a standalone download, use `python council.py` in place of `PYTHONPATH=backend python -m app.agents.council`. The exit codes are 0 for advice, 1 for escalation and 2 for invalid inputs. Replay needs no model. It recomputes the decision from recorded rounds and checks the case fingerprint. The fingerprint detects case mismatches. It does not authenticate ballots or prove that agents ran.

## Case format

```json
{
  "question": "Which diagnostic should run next?",
  "options": {"trace": "Measure waits", "paired": "Compare builds on one host"},
  "reviewers": {"storage": "Database engineer", "ops": "Scheduler specialist", "design": "Experimental designer"},
  "evidence": {"a": "Burst 1 dropped 51 requests", "b": "Burst 2 dropped 244 requests"}
}
```

Provide 2–8 options, 3–7 reviewer roles and 1–16 evidence entries. Use lowercase identifiers. A recommendation needs at least two distinct supporting evidence IDs. Add provenance, measurements and counterexamples. The example illustrates the format only.

## Protocol

1. The chair records a provisional choice. Reviewers answer concurrently without seeing it or one another's replies.
2. The chair asks one challenge per reviewer. Reviewers who returned valid first answers can revise after reading the initial positions. A failed first ballot cannot join the discussion later.
3. The chair evaluates the revised answers. Every ballot contains a choice or `abstain`, evidence IDs, a short justification and an observation that would change the answer.
4. Count each final position once. Require agreement with the chair and at least two thirds of all configured seats, rounded up. Missing votes and abstentions never reduce this threshold. Missing chair rounds, insufficient citations or no qualifying choice trigger escalation.
5. Keep the minority view in the report. When its predicted outcome occurs, make a new case with the measurements and revisit the choice. Prior votes are context only.

The model adapter makes at most 2N + 3 calls, with a 60-second timeout per call, no retries and 512 generated tokens requested per reply. The server may continue work after client cancellation. Separate prompts to one model can share biases. Counts express agreement, not calibrated probabilities. The validator checks evidence identifiers, not factual accuracy or source independence. Inspect the underlying measurements before acting.
