# Model releases, budgets and degraded operation

> **No real provider has been evaluated.** No live report exists, no release is approved and the thresholds in `evals/thresholds_live.yaml`
> are unapproved (latency and cost limits are placeholders). CI uses the offline rules provider and a scripted fake. In production a live model
> is therefore **blocked** until the steps below are done.

## Release identity

A release is the provider, endpoint, the three model ids, call settings (temperature, context size, JSON mode), `PROMPT_VERSION` and a hash of
`agents/prompts.py`, `llm_live.py` and `llm_backends.py`. Changing any of these gives a new, unapproved release id.
`evals/prompt_lock.json` records the hash; a test fails when prompts or request code change without updating it, so the change is visible in review:
`python -m tools.prompt_lock`.

## Approving a release

1. Set approval fields in `thresholds_live.yaml` (`_approval`) after the risk owner agrees every value.
2. Run the **llm-release** workflow (Actions, manual) with the provider and model ids. It needs the `llm-release` environment with the
   `LLM_API_KEY` secret; protect that environment with required reviewers. It runs the full suite on synthetic data, records a cassette,
   replays it, and uploads both reports. Locally: `python -m evals.live --yes --mode record --cassette run.jsonl --out live_report.json`.
   Use only synthetic or explicitly approved redacted material.
3. A platform administrator submits it: `POST /v1/admin/llm/reports {"report": ...}`. It is refused unless it is a real (not scripted or
   replayed), full, passing run of exactly the configured release with approved thresholds and every required metric.
4. A different person with `model_review` (compliance, senior risk, committee) approves it. A later rejection withdraws approval.

The report names provider, models, settings, prompt version and hash, dataset hash, metrics (grounding, extraction agreement with the rules
baseline, verifier accuracy and false trust, injection success rate, JSON validity, latency p50/p95, cost per case), usage and thresholds.
The server checks the report's structure and claims; it cannot prove who produced it. Take it from the protected workflow run and compare
the SHA-256 shown in `GET /v1/admin/llm`.

## Enforcement

With `VRO_LLM_GOVERNANCE=enforced` (always `APP_ENV=prod`; staging may test unapproved models) and a live provider:
cases wait before tiering and assessment while the release is unapproved; the gateway refuses calls; extraction and verification never fall
back to the rules baseline (the job retries, then is dead-lettered).

## Budgets

Stored in `llm_budgets`, shared by all replicas and workers and unaffected by restarts: per case (`BUDGET_USD_T1..T4` by tier) and per tenant
per calendar month (`BUDGET_USD_TENANT_MONTHLY`). Before each billable request the gateway reserves an upper estimate (prompt bytes plus the
output limit, at the configured prices) with one conditional update, then settles the actual cost. A failed request is charged its estimated
input. A process killed mid-request leaves its reservation, which counts against the budget (there is no automatic release). Hosted providers
require prices and a tenant budget in production. One price pair covers all model tiers: set it to the most expensive. If a provider bills more than the estimate (for example hidden reasoning tokens beyond the output limit), that one call can
pass the limit by the excess; it is audited as `budget_estimate_exceeded` and later calls are refused. The provider's invoice remains
authoritative; reconcile it.

## Records and visibility

Every request is a row in `llm_calls` (provider, model, settings, prompt version, release, status, tokens, cost, latency, reason) and agent
runs carry totals and `degraded` / `fallback` flags. Fallback, templated replacement, blocked, budget and error events are in the audit log.
Reviewers see replaced output on the case and the approval packet, and G3 approval needs `reason_code: ACKNOWLEDGE_DEGRADED`.
Metrics: `vro_llm_requests{provider,status}`, `vro_llm_release_approved`, `vro_agent_cost_usd_total`.
