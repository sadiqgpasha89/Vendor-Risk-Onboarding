# Root developer commands for the canonical application in vro-agents/. The archived FastAPI app lives in legacy/ and is not built from here.
APP := vro-agents
VENV := $(CURDIR)/.venv
PY ?= $(if $(wildcard $(VENV)/bin/python),$(VENV)/bin/python,python3)
SMOKE_URL ?= http://127.0.0.1:8000

.PHONY: help install synth test evals contracts lint ci run demo smoke smoke-up build up down logs clean

help:
	@echo "make install    create .venv and install the app with dev and prod extras"
	@echo "make test       unit + integration tests (PostgreSQL tests run when VRO_TEST_DATABASE_URL is set)"
	@echo "make evals      evaluation suite with merge gates"
	@echo "make contracts  export JSON schemas"
	@echo "make lint       ruff"
	@echo "make ci         synth, contracts, test, evals, live-eval plumbing check"
	@echo "make run        canonical API + UI on http://localhost:8000"
	@echo "make demo       run every synthetic scenario from the CLI"
	@echo "make smoke      start the API as Docker does and drive a case through it"
	@echo "make smoke-up   run the smoke test against the running stack (SMOKE_URL)"
	@echo "make build      build the container image"
	@echo "make up / down / logs   local Docker Compose stack (API + PostgreSQL + Redis)"

install:
	python3 -m venv $(VENV)
	$(VENV)/bin/pip install --upgrade pip
	$(VENV)/bin/pip install -e "$(APP)[dev,prod]"

synth test evals contracts demo ci run:
	$(MAKE) -C $(APP) $@ PY="$(PY)"

lint:
	cd $(APP) && $(PY) -m ruff check .

smoke:
	$(MAKE) -C $(APP) smoke PY="$(PY)"

smoke-up:
	cd $(APP) && $(PY) -m tools.smoke --url $(SMOKE_URL)

build:
	docker build -t vro-agents:local -f $(APP)/Dockerfile $(APP)

up:
	docker compose up -d --build --wait

down:
	docker compose down

logs:
	docker compose logs -f

clean:
	find $(APP) -type d -name __pycache__ -exec rm -rf {} +
