# Vendor Risk Onboarding

🌐 **Live page (use case walkthrough): [https://sadiqgpasha89.github.io/Vendor-Risk-Onboarding/](https://sadiqgpasha89.github.io/Vendor-Risk-Onboarding/)**

Human-in-the-loop, evidence-first vendor / third-party risk onboarding for regulated institutions. Agents propose; deterministic code and
authorised humans decide.

**One application is canonical: [`vro-agents/`](vro-agents/).** It is the only supported API, UI, workflow, data model and security model. The
earlier FastAPI/LangGraph platform is archived, demo-only, in [`legacy/`](legacy/). See the [migration note](docs/MIGRATION.md).

> Reference implementation tested with synthetic data. It is not a compliance product; [BUILD_LOG](vro-agents/docs/BUILD_LOG.md) and the open
> [issues](https://github.com/sadiqgpasha89/Vendor-Risk-Onboarding/issues) say what is not yet verified.

## Quick start

All commands run from the repository root.

```bash
make install     # creates .venv and installs the app with dev and prod extras (Python 3.11+)
make test        # unit and integration tests
make evals       # evaluation suite with merge gates
make run         # API + UI at http://localhost:8000 (SQLite, offline rules provider)
```

With Docker (API + worker + PostgreSQL/pgvector + Redis, bound to 127.0.0.1):

```bash
make up          # build and start, waits until healthy
make smoke-up    # end-to-end check against the running stack
make down
```

`make smoke` runs the same check without Docker, against a local process started with the Dockerfile's command.

PDF OCR needs the system packages `tesseract-ocr` and `poppler-utils`.

Open `/`, pick a role, load a synthetic scenario and drive the case through the gates. Development tokens look like
`Authorization: Bearer dev.<user>.<role>[.<tenant>]` and are refused outside local development.

## Continuous integration

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs on every pull request and push to `main`: lint, tests on Python 3.11 and 3.12 with
live PostgreSQL and Redis (any skipped test fails the run), evaluation gates, contract check, dependency audit, secret scan, image build and
scan, and the Compose smoke test. `make ci` runs the local part. Require the `ci-ok` check in branch protection.

## Workflow

`NEW → INTAKE_REVIEW (G0) → SCREENING (G1) → TIERING (G2) → DUE_DILIGENCE → ASSESSMENT → VERIFICATION → HUMAN_REVIEW (G3) → CONTRACTING →
FINAL_APPROVAL (G4) → ONBOARDED → MONITORING`, plus `ON_HOLD`, `REJECTED` and `OFFBOARDING`. No path approves a vendor automatically.

## Repository layout

| Path | Contents |
|---|---|
| `vro-agents/` | **Canonical application**: API, UI, workflow, policy packs, migrations, tests, evals, Dockerfile, Kubernetes example |
| `docker-compose.yml`, `Makefile` | Root entry points for the canonical application |
| `docs/` | Migration and deprecation notes |
| `legacy/` | Archived FastAPI/LangGraph application. Demo only |
| `index.html`, `site/`, `*.md`, `*.png` | Project web page and article |

## Documentation

- [API reference](vro-agents/docs/API.md)
- [Architecture](vro-agents/docs/ARCHITECTURE.md) and [decision records](vro-agents/docs/adr/)
- [Security model](vro-agents/docs/SECURITY.md) and [threat model](vro-agents/docs/THREAT_MODEL.md)
- [Evidence documents](vro-agents/docs/DOCUMENTS.md) and [extraction validation](vro-agents/docs/DOCUMENT_VALIDATION.md)
- [Jobs and workers](vro-agents/docs/JOBS.md)
- [Model releases and budgets](vro-agents/docs/LLM_RELEASES.md)
- [Policy governance](vro-agents/docs/POLICY_GOVERNANCE.md)
- [Access control](vro-agents/docs/ACCESS_CONTROL.md)
- [Sanctions screening](vro-agents/docs/SANCTIONS.md)
- [PostgreSQL](vro-agents/docs/POSTGRES.md), [runbook](vro-agents/docs/RUNBOOK.md), [live LLM](vro-agents/docs/LIVE_LLM.md)
- Configuration: copy [`vro-agents/.env.example`](vro-agents/.env.example) to `vro-agents/.env`
