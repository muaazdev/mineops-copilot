SHELL := /bin/bash
SEED ?= 42
SCALE ?= medium
# RESTRICTED=1 adds an override for hosts that forbid raising rlimits (see the file header).
# PROXY_CA=/path/ca.crt adds the CA of a TLS-intercepting egress proxy to containers that download.
COMPOSE_FILES := -f deploy/compose/docker-compose.yml $(if $(RESTRICTED),-f deploy/compose/docker-compose.restricted.yml) $(if $(PROXY_CA),-f deploy/compose/docker-compose.proxy-ca.yml)
COMPOSE := PROXY_CA=$(PROXY_CA) docker compose --env-file .env $(COMPOSE_FILES)
GEN_DIR := data/generated

LLM_MODEL ?= $(shell grep -E '^MINEOPS_LLM_MODEL=' .env 2>/dev/null | cut -d= -f2)

.PHONY: setup env up up-all up-llm llm-pull llm-smoke down migrate seed corpus ingest eval-retrieval lint test fmt

env:
	@test -f .env || { cp .env.example .env; echo "created .env from .env.example"; }

setup: env
	uv sync --all-packages
	uv run pre-commit install
	@echo "pnpm install: no-op until M7 (gateway)"

up: env
	$(COMPOSE) --profile core up -d --wait

up-all: env
	$(COMPOSE) --profile core --profile search up -d --wait

up-llm: env
	$(COMPOSE) --profile llm up -d --wait

llm-pull: up-llm
	$(COMPOSE) exec ollama ollama pull $(LLM_MODEL)

llm-smoke:
	uv run python scripts/llm_smoke.py

down:
	$(COMPOSE) --profile core --profile search --profile dashboards --profile llm down

migrate:
	uv run alembic -c packages/mineops-data/alembic.ini upgrade head

seed:
	uv run mineops-data generate --seed $(SEED) --scale $(SCALE) --out $(GEN_DIR)/
	uv run mineops-data load --from $(GEN_DIR)/

corpus:
	uv run mineops-data corpus --out data/corpus

ingest:
	uv run mineops-retrieval ingest --corpus data/corpus

eval-retrieval:
	uv run python eval/retrieval_eval.py

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	@echo "eslint: no-op until M7 (gateway)"

test:
	uv run pytest
	@echo "jest: no-op until M7 (gateway)"

fmt:
	uv run ruff check --fix .
	uv run ruff format .
