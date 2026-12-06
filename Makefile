# Developer shortcuts. Recipes are single commands so they run the same under
# GNU make on Linux, macOS and Windows. Tools run as `python -m <tool>` rather than
# through .venv console-script launchers (alembic.exe, pytest.exe, ...), which Windows
# Smart App Control can block.

COMPOSE_FILE := infra/docker-compose.yml
# Pass .env to Compose only when it exists, so `make up` works on a fresh clone.
ENV_FILE := $(if $(wildcard .env),--env-file .env,)
COMPOSE := docker compose -f $(COMPOSE_FILE) $(ENV_FILE)
SERVICE ?=
MINUTES ?= 60
HOURS ?= 48

.DEFAULT_GOAL := help
.PHONY: help install up down ps logs lint fmt typecheck test check schemas migrate migrate-down revision demo-order seed ingester book-check signals signals-once signals-report docker-build docker-migrate docker-seed docker-book-check docker-signals docker-signals-once docker-signals-report docker-signals-stop

help: ## List available targets
	@uv run --no-sync python -c "import re; [print(f'{m[0]:<19}{m[1]}') for m in re.findall(r'^([a-z-]+):.*?## (.*)$$', open('Makefile').read(), re.M)]"

install: ## Install Python and all dependencies into .venv
	uv sync --all-packages

up: ## Start Postgres/TimescaleDB and Redis; wait until healthy
	$(COMPOSE) up -d --wait

down: ## Stop containers (data volumes are kept)
	$(COMPOSE) down

ps: ## Show container status
	$(COMPOSE) ps

logs: ## Follow logs: make logs SERVICE=postgres
	$(COMPOSE) logs -f --tail=200 $(SERVICE)

lint: ## Lint and check formatting (ruff)
	uv run python -m ruff check .
	uv run python -m ruff format --check .

fmt: ## Auto-fix lint issues and format code
	uv run python -m ruff check --fix .
	uv run python -m ruff format .

typecheck: ## Static type check (mypy --strict)
	uv run python -m mypy

test: ## Run the test suite (pytest)
	uv run python -m pytest

check: lint typecheck test ## Everything CI runs on code

schemas: ## Export event JSON Schemas to docs/events
	uv run python -m common.schema_export docs/events

migrate: ## Apply database migrations (uses DATABASE_URL from env or .env)
	uv run python -m alembic upgrade head

migrate-down: ## Roll back the most recent migration
	uv run python -m alembic downgrade -1

revision: ## New migration from model changes: make revision MSG="add x"
	uv run python -m alembic revision --autogenerate -m "$(MSG)"

demo-order: ## Place and cancel one order on the Kalshi DEMO exchange (needs a demo key)
	uv run python -m kalshi_client.demo_place_cancel

seed: ## Sync series/events/markets from Kalshi into the database (INGESTER_SERIES)
	uv run python -m ingester sync

ingester: ## Run the market data ingester in the foreground (Ctrl+C stops it)
	uv run python -m ingester run

book-check: ## Run the ingester, then report how often local books matched REST: make book-check MINUTES=60
	uv run python -m ingester verify --minutes $(MINUTES)

signals: ## Run the NWS signals service in the foreground (Ctrl+C stops it)
	uv run python -m signals run

signals-once: ## Fetch every NWS product once and print what was stored
	uv run python -m signals once

signals-report: ## Check stored NWS data has no long gaps: make signals-report HOURS=48
	uv run python -m signals report --hours $(HOURS)

# The same commands inside Docker, for machines where the local Python can't run
# (for example Windows with Smart App Control on). Needs only Docker Desktop.
TOOLS := $(COMPOSE) --profile tools run --rm tools

docker-build: ## Build the Python tools image used by the docker-* targets
	$(COMPOSE) --profile tools build tools

docker-migrate: docker-build ## make migrate, inside Docker
	$(TOOLS) python -m alembic upgrade head

docker-seed: docker-build ## make seed, inside Docker
	$(TOOLS) python -m ingester sync

docker-book-check: docker-build ## make book-check, inside Docker: make docker-book-check MINUTES=60
	$(TOOLS) python -m ingester verify --minutes $(MINUTES)

docker-signals: docker-build ## Start the signals service in the background (restarts itself)
	$(COMPOSE) --profile signals up -d signals

docker-signals-once: docker-build ## make signals-once, inside Docker
	$(TOOLS) python -m signals once

docker-signals-report: docker-build ## make signals-report, inside Docker: make docker-signals-report HOURS=48
	$(TOOLS) python -m signals report --hours $(HOURS)

docker-signals-stop: ## Stop the background signals service
	$(COMPOSE) --profile signals stop signals
