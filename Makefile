SHELL := /bin/bash
.DEFAULT_GOAL := help

ENV_FILE ?= .env
HOST ?= 127.0.0.1
PORT ?= 9000
WEB_DIR ?= web
WEB_HOST ?= 127.0.0.1
WEB_PORT ?= 9500
WAIT_TIMEOUT ?= 300
# Berapa container worker. Dibaca dari .env kalau ada (RETRIV_WORKER_REPLICAS),
# supaya satu tempat mengatur kapasitas; `make run RETRIV_WORKER_REPLICAS=3`
# tetap menang untuk percobaan sekali jalan.
RETRIV_WORKER_REPLICAS ?= $(or $(shell grep -s '^RETRIV_WORKER_REPLICAS=' $(ENV_FILE) | tail -1 | cut -d= -f2),1)

UV_RUN := uv run --env-file $(ENV_FILE) --
COMPOSE := docker compose --env-file $(ENV_FILE)
COMPOSE_WORKER := $(COMPOSE) up -d --scale worker=$(RETRIV_WORKER_REPLICAS) worker

.PHONY: help install infra worker run-worker run-build migrate bootstrap api run web status logs down test test-postgres test-e2e check check-env sql-role

help:
	@printf '%s\n' \
		'Usage: make <target>' \
		'' \
		'  run       Start the API and the web dev server, reusing the worker image' \
		'  run-build Rebuild the worker image, then start the API and the web dev server' \
		'  api       Start the worker without rebuilding, then run only the API' \
		'  web       Run only the web dev server (API must already be running)' \
		'  worker    Build and start the processing worker (Docker)' \
		'  run-worker Start the worker without rebuilding it' \
		'  infra     Start and wait for PostgreSQL, ClamAV, and Jaeger' \
		'  sql-role  Create or repair the read-only SQL role and its grants' \
		'  migrate   Apply database migrations' \
		'  status    Show infrastructure container status' \
		'  logs      Follow infrastructure logs' \
		'  down      Stop infrastructure containers' \
		'  install   Install project and development dependencies' \
		'  test      Run the test suite' \
		'  test-postgres Run the Postgres-only tests against a scratch database' \
		'  check     Run tests, lint, and type checking'

check-env:
	@test -f "$(ENV_FILE)" || { \
		printf 'Missing %s. Create it from .env.example and configure its secrets.\n' "$(ENV_FILE)"; \
		exit 1; \
	}

install:
	uv sync

# Everything except the worker and object storage. The worker is a Docker
# container, so it is started separately by `make run-worker` or `make worker`.
# Object storage is an external S3-compatible provider; its buckets must exist
# before the API or worker can use them.
#
# Jaeger is here rather than behind an opt-in flag because the API and the
# worker both export OTLP to it on every run: with it absent, tracing is
# enabled and silently dropping spans, and the UI at :16686 answers nothing.
# It costs one 512m container and no startup wait, so every run path -- api,
# run, run-build -- gets a working trace viewer for free.
#
# sql-role runs last and as a separate step because `up --wait` is the wrong
# tool for a one-shot service: it waits for a container to be *running*, and
# this script finishes in under a second, so compose reports the exit as a
# failure and returns 1 even when the script succeeded. `run --rm` waits for the
# job to finish and hands back its exit code, which is what a build step needs.
infra: check-env
	$(COMPOSE) up -d --wait --wait-timeout $(WAIT_TIMEOUT) \
		postgres clamav jaeger
	$(MAKE) sql-role

migrate: infra
	$(UV_RUN) alembic upgrade head

# Build the worker image and start it. The slow path, and the only one that
# picks up a change in the worker's source or its Dockerfile.
worker: check-env
	@printf 'Worker  %s container(s)\n' '$(RETRIV_WORKER_REPLICAS)'
	$(COMPOSE) up -d --build --scale worker=$(RETRIV_WORKER_REPLICAS) worker

# The same worker from the image already built. Compose builds it only when
# the image is missing, so a restart costs seconds instead of an ONNX
# runtime and OCR model rebuild.
run-worker: check-env
	@printf 'Worker  %s container(s)\n' '$(RETRIV_WORKER_REPLICAS)'
	$(COMPOSE_WORKER)

# The shared front half of `api` and `run`: start the worker without
# rebuilding it, the reader role, and the migrations. Split out so the
# API-only and API+web targets do not carry two copies of the same steps.
#
# The reader role is brought up here too, and not only through `infra`, because
# neither run target depends on it: with the DSN configured the API calls
# verify_reader() during startup and refuses to start against a missing role,
# so a developer running `make api` on a fresh clone would hit a failure whose
# cause is one compose service they never named.
bootstrap: run-worker sql-role
	@$(UV_RUN) alembic upgrade head

# Migrate, then run the API in the foreground. Runs the worker but never
# rebuilds it; `make run-build` is the one that rebuilds.
api: bootstrap
	$(UV_RUN) uvicorn app.main:app --host $(HOST) --port $(PORT)

# Everything `api` starts, plus the Vite dev server, in one foreground recipe.
# The two servers are background jobs of this shell, so they share one process
# group: Ctrl-C reaches both at once, and if either exits on its own the trap
# stops the other instead of leaving a half-running stack behind. Ctrl-C is a
# normal way to stop a dev stack, so the interrupted path exits 0; a server
# dying on its own still fails the target with its own status.
run: bootstrap
	@api_pid=''; web_pid=''; interrupted=0; \
	cleanup() { \
		trap - EXIT INT TERM; \
		[ -n "$$web_pid" ] && kill -TERM "$$web_pid" 2>/dev/null || true; \
		[ -n "$$api_pid" ] && kill -TERM "$$api_pid" 2>/dev/null || true; \
		wait 2>/dev/null || true; \
	}; \
	trap cleanup EXIT; \
	trap 'interrupted=1' INT TERM; \
	printf 'API   http://%s:%s\n' '$(HOST)' '$(PORT)'; \
	printf 'Web   http://%s:%s\n' '$(WEB_HOST)' '$(WEB_PORT)'; \
	printf 'Worker %s container(s), 1 parser each\n' '$(RETRIV_WORKER_REPLICAS)'; \
	$(UV_RUN) uvicorn app.main:app --host $(HOST) --port $(PORT) & api_pid=$$!; \
	(cd $(WEB_DIR) && npm run dev -- --host $(WEB_HOST) --port $(WEB_PORT)) & web_pid=$$!; \
	wait -n "$$api_pid" "$$web_pid"; status=$$?; \
	[ "$$interrupted" = 1 ] && status=0; \
	exit $$status

# Only the Vite dev server, for when the API is already running elsewhere.
web: check-env
	cd $(WEB_DIR) && npm run dev -- --host $(WEB_HOST) --port $(WEB_PORT)

# Create or repair the read-only SQL role and its grants. Idempotent and fast,
# so it is also the recovery path when the password in .env has been rotated or
# the role has been dropped.
sql-role: check-env
	$(COMPOSE) run --rm postgres-init

# Rebuild the worker image, then do what `make run` does (API + web).
run-build: worker
	@$(MAKE) run

status: check-env
	$(COMPOSE) ps

logs: check-env
	$(COMPOSE) logs -f

down: check-env
	$(COMPOSE) down

test:
	uv run pytest -q

# Whether the Postgres-only tests can run, and where. They DELETE
# everything they find, so the target refuses to run them against the
# application database: it creates (or reuses) a scratch database instead,
# migrates it, and points TEST_POSTGRES_URL at that. The guard inside
# tests/test_postgres_integration.py is the second line of defence; this
# target is the one that makes the safe thing the easy thing.
test-postgres: check-env
	@set -a; . ./$(ENV_FILE); set +a; \
	scratch_url="postgresql+asyncpg://$$POSTGRES_USER:$$POSTGRES_PASSWORD@127.0.0.1:7432/retriv_test"; \
	PGPASSWORD="$$POSTGRES_PASSWORD" psql -h 127.0.0.1 -p 7432 -U "$$POSTGRES_USER" -d postgres \
		-tAc "SELECT 1 FROM pg_database WHERE datname='retriv_test'" 2>/dev/null | grep -q 1 \
		|| PGPASSWORD="$$POSTGRES_PASSWORD" psql -h 127.0.0.1 -p 7432 -U "$$POSTGRES_USER" -d postgres \
			-c "CREATE DATABASE retriv_test" >/dev/null; \
	RETRIV_DATABASE_URL="$$scratch_url" uv run alembic upgrade head >/dev/null; \
	printf 'Postgres tests against retriv_test (the dev database is not touched)\n'; \
	TEST_POSTGRES_URL="$$scratch_url" uv run pytest tests/test_postgres_integration.py -q

# Real-request E2E suite: provisions a scratch retriv_e2e database (never touching
# retriv dev DB or Cloudflare R2) and calls the real embedding endpoint from .env.
test-e2e: check-env
	@set -a; . ./$(ENV_FILE); set +a; \
	scratch_url="postgresql+asyncpg://$$POSTGRES_USER:$$POSTGRES_PASSWORD@127.0.0.1:7432/retriv_e2e"; \
	PGPASSWORD="$$POSTGRES_PASSWORD" psql -h 127.0.0.1 -p 7432 -U "$$POSTGRES_USER" -d postgres \
		-tAc "SELECT 1 FROM pg_database WHERE datname='retriv_e2e'" 2>/dev/null | grep -q 1 \
		|| PGPASSWORD="$$POSTGRES_PASSWORD" psql -h 127.0.0.1 -p 7432 -U "$$POSTGRES_USER" -d postgres \
			-c "CREATE DATABASE retriv_e2e" >/dev/null; \
	RETRIV_DATABASE_URL="$$scratch_url" uv run alembic upgrade head >/dev/null; \
	printf 'Real-request E2E against retriv_e2e + real embeddings (%s)\n' "$$RETRIV_EMBEDDING_BASE_URL"; \
	E2E_POSTGRES_URL="$$scratch_url" uv run pytest tests/e2e -v

check:
	uv run pytest -q
	uv run ruff check .
	uv run mypy app worker alembic tests
