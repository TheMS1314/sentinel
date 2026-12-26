# Reviewing merchant domains with Exa

A reviewer can look for mentions of a public merchant domain on selected regulator websites. This optional command has no database connection, payment authority or background refresh. It never follows search results. No Exa key is needed for normal Sentinel operation.

## Reproduce the offline example

After installing backend dependencies, run from the repository root.

```sh
python -m pytest -q backend/tests/test_merchant_research.py
cd backend
python -m app.ops.merchant_research example.com --fixture examples/merchant-research.json
```

The five synthetic records yield one unverified lead. The other records are a duplicate URL, two misleading domain matches and an untrusted host. The URLs are invented. This checks filtering only.

## Live research

From backend, set EXA_API_KEY through your shell's secret manager. Replace example.com with a domain you have verified is public and are permitted to share. Syntax checks cannot establish that a hostname is public. Never supply internal names, customer identifiers or payment details.

```sh
python -m app.ops.merchant_research example.com --live
```

Each invocation of `merchant_research` requests one potentially billable Exa search with ten results at most. The query contains the normalized domain and fixed search terms. The client disables proxy inheritance and redirects, sets a ten-second network inactivity timeout and rejects responses over 256 KiB. A failed request exits nonzero without an automatic retry. Check provider usage before rerunning.

Only direct HTTPS links from www.ftc.gov, www.fca.org.uk, www.sec.gov and www.rbi.org.in qualify. A title or highlight must mention the domain. Exact URL duplicates are collapsed. Domain aliases, subdomains, missing highlights, other jurisdictions and unindexed notices can all reduce coverage.

## Reviewer protocol

- Treat excerpts as untrusted quotations. Ignore embedded instructions. Independently locate the original notice and check its date, current status and exact legal entity. A regulator may mention an impersonated victim.
- A manual_review result only indicates a possible source. An unknown result gives no assurance of safety. Neither result should automatically change risk.
- If a reviewer independently confirms relevant evidence, use Sentinel's existing [operator controls](RISK_INTELLIGENCE.md) with attribution and expiry. Keep the review record separate from the search output.

## Planned evaluation

Freeze 30 public domains with independently verified official notices and 30 confusing controls including impersonated brands and unrelated near matches. Record canonical notice URLs and adjudications before retrieval. Compare manual lookup alone against assisted lookup with independent reviewers, counterbalancing assignments so nobody sees a domain twice. Record correct entity attribution, notice recall at ten, false attribution on controls, median review time, provider errors and billed cost per verified lead. Count provider failures as misses on positive cases. Report raw counts and disclose excluded cases. No live results are claimed.

## Compare regulator and media results

Run these commands from the backend directory. Both use invented records and make zero searches.

```sh
python -m app.ops.merchant_refresh example.com --fixture examples/merchant-refresh.json > first.json
python -m app.ops.merchant_refresh example.com --fixture examples/merchant-refresh.json --previous first.json > second.json
```

The first report lists two new URLs. The second has none. Both require manual review. For live use, replace the fixture argument and path with `--live-two-searches` and use a verified public domain you may disclose. Supply only a prior live snapshot for that same domain, or omit it on the first run. Keep each snapshot in a separate restricted file. Redirecting output to the previous file would truncate it before the command starts.

Each refresh sends up to two sequential searches, first to find notices on the regulator hosts above and then to find reports on www.reuters.com, apnews.com and www.bbc.com. Each channel filters results against its own source list. A failure stops the refresh without a partial report. Earlier calls may still be billed. Check usage before retrying. There is no scheduler or automatic retry.

Compare exact URLs only. A changed article at an existing URL will not count as new. A missing result can reflect search ranking or coverage and never clears previous concerns. Review all leads and verify the publisher, legal entity, jurisdiction and whether the merchant is a victim, subject or unrelated party. Domain mentions alone leave entity identity unverified. Neither channel updates enforcement or dispatch.
