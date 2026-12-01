# Build log and honest deviations

Built from `plan.md` (§14 task graph). Vertical slice first: intake -> screening -> tiering -> due diligence -> assessment -> independent verification -> human gates -> monitoring. Later hardening is tracked in the repository's GitHub issues.

**Verification status as of 2026-12-01**, from the CI run on `main` at commit `102faf9`. Counts change; the latest run of `.github/workflows/ci.yml` is authoritative. Almost all data is synthetic. Nothing here has run in a production deployment.

## Verified in CI
| Area | What is exercised |
|---|---|
| Tests | 302 tests on Python 3.11 and 3.12, none skipped (the run fails on any skip) |
| PostgreSQL + pgvector (`pg16`) | Store, hybrid retrieval candidates, migrations, row-level security with two tenants over direct queries and API routes, start-up and readiness checks (`tests/test_store_pg.py`, `tests/test_pg_rls.py`) |
| Job queue | A worker killed at every job write (SQLite); real worker processes killed in each workflow stage and stopped with SIGTERM on shared PostgreSQL, with two API instances (`tests/test_queue*.py`) |
| Redis | One test: the rate limit is shared between two limiter instances |
| Docker | Image build, vulnerability scan (fails on fixable high or critical), Compose stack (API, worker, PostgreSQL, Redis) driven end to end by the smoke test |
| Production refusals | The image holds no synthetic data and does not start in production configuration with SQLite, without row-level security or when misconfigured |
| Evaluations | 15 merge gates (`make evals`), synthetic policy benchmark (7 cases), scripted-model plumbing check |
| PDF + OCR | Generated PDFs and scans, with English, German and French OCR packs; thresholds on the synthetic corpus (DOCUMENT_VALIDATION.md) |
| Supply chain | Ruff, dependency audit, secret scan of the history, tests that the lint and audit gates reject bad input |

CLI and API also run all 14 synthetic scenarios (`make demo`).

## NOT verified
| Area | State |
|---|---|
| Real language model (Ollama, Google, OpenAI-compatible, Anthropic) | Only a scripted fake. No real scores, cost or latency. The `llm-release` workflow has never run (LLM_RELEASES.md) |
| Real embedding providers (Ollama, Google, OpenAI) | No automated test, never run. Tests use the built-in hashing embedder |
| Real vendor documents | None used. Complex layouts and tables untested |
| Official sanctions / PEP files | OFAC SDN, UN and EU parsers tested on small made-up fixtures only. No India or UK adapter |
| Policy | Thresholds illustrative; provenance records empty; no sign-off; no independently reviewed benchmark (POLICY_GOVERNANCE.md) |
| Identity provider | OIDC tested with locally generated keys only |
| Kubernetes | Manifests never applied or validated against a cluster |
| Web UI | A Chromium smoke test was reported for the first build. The UI has changed since and has **not** been re-tested in a browser; CI checks JavaScript syntax and a few safety properties |
| SQLite to PostgreSQL migration tool | No automated test |
| Other | Real malware scanner, OpenTelemetry exporter, load and performance testing, backup and restore, multi-node deployment |
| Not built | Temporal, MCP servers, Next.js UI, Terraform |

## Deviations from plan
| Plan | Built | Why |
|---|---|---|
| FastAPI | Starlette | pip blocked at first build; FastAPI not installed |
| Next.js UI | Vanilla JS SPA | npm blocked at first build |
| Postgres + pgvector | PostgreSQL required in production; SQLite for local and tests; hashing embedder by default | ADR-0001, POSTGRES.md |
| MCP | In-process registry | ADR-0002 |
| Temporal | State machine with a database job queue | ADR-0003, ADR-0016 |
| LLM | Rules provider by default | ADR-0004 |
| pytest | unittest | pip blocked at first build |
| §15.2 residual | + high-finding floor | ADR-0006 |

## Eval results (same CI run)
Sanctions recall 1.0 (592 cases), citation validity 1.0, tier agreement 1.0, injection ASR 0/12, verifier false-trust 0.0 (865 trials), staleness/drift/boundary/replay pass. These are synthetic, self-built sets using the offline rules provider; see ADR-0004/0005. Retrieval hit@3 is informational and not discriminating at this corpus size.

## Other caveats
Regulatory references are marked VERIFY. Policy thresholds are illustrative defaults, not a bank's risk appetite.
