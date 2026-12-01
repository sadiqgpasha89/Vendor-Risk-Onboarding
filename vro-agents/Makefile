PY ?= python3
export PYTHONPATH := .

.PHONY: help synth test evals benchmark evals-documents evals-live evals-live-dry contracts run demo lint ci smoke worker

help:
	@echo "make synth      generate synthetic data (deterministic)"
	@echo "make test       unit + integration tests (stdlib unittest)"
	@echo "make evals      full evaluation suite with merge gates"
	@echo "make evals-live  evals against the model configured in .env (needs LLM_PROVIDER)"
	@echo "make evals-live-dry  live-provider plumbing check with a scripted fake backend"
	@echo "make contracts  export/check JSON schemas"
	@echo "make run        API + UI on http://localhost:8000"
	@echo "make demo       run every synthetic scenario from the CLI"
	@echo "make ci         lint, contract check, tests and evaluations (what CI runs)"
	@echo "make smoke      start the API as Docker does and drive a case through it"

synth:
	$(PY) -m tools.synth.generate

test:
	$(PY) -W ignore -m tools.run_tests $(TEST_ARGS)

evals:
	$(PY) -W ignore -m evals.runner --json evals/last_report.json

benchmark:
	$(PY) -W ignore -m evals.benchmark --json evals/benchmark_report.json

evals-documents:
	$(PY) -W ignore -m evals.documents $(DOC_ARGS)

evals-live:
	$(PY) -W ignore -m evals.live --yes

evals-live-dry:
	$(PY) -W ignore -m evals.live --backend scripted --quick --out evals/live_report.json

contracts:
	$(PY) -m tools.export_contracts

worker:
	$(PY) -m vro.worker

run: synth
	$(PY) -m uvicorn "vro.api:create_app" --factory --host 0.0.0.0 --port 8000

demo: synth
	VRO_DB_PATH=:memory: $(PY) -W ignore -m vro.cli demo

lint:
	$(PY) -m ruff check .

smoke: synth
	$(PY) -m tools.smoke --serve

# The contract check runs first, on the committed files: regenerating them before checking would hide drift.
ci: lint synth
	$(PY) -m tools.export_contracts --check
	$(MAKE) test evals evals-documents benchmark evals-live-dry PY="$(PY)"
