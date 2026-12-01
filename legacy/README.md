# Legacy FastAPI / LangGraph application (ARCHIVED, demo only)

**Not supported. Do not deploy it with real data.** The canonical application is [`../vro-agents`](../vro-agents). This code is kept so the
earlier design can be read and demonstrated. It receives no fixes beyond keeping it clearly isolated.

**The API is disabled by default.** It starts only with `LEGACY_DEMO_ENABLED=1`, and never with `APP_ENV` set to production or staging.
This is the answer to the missing authorization and tenant isolation: the application is switched off rather than hardened.

Known gaps compared with the canonical application: no tenant isolation, routes check authentication but not roles, and document upload does not
store or analyse files.

To run the demo locally with synthetic data, from this folder:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
make db-init && LEGACY_DEMO_ENABLED=1 make dev
```

The Celery worker and Flower services were removed: the task module they started never existed. The documents in `docs/` and `QUICK_START.md`
describe this archived application only. See [the migration note](../docs/MIGRATION.md).
