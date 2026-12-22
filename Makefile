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
.PHONY: help install up down ps logs lint fmt typecheck test check schemas migrate migrate-down revision demo-order seed ingester book-check api openapi docker-build docker-migrate docker-seed docker-book-check docker-api docker-api-stop docker-api-secret docker-dashboard docker-dashboard-stop dashboard signals signals-once signals-report docker-signals docker-signals-once docker-signals-report docker-signals-stop risk kill docker-risk docker-risk-stop docker-kill engine model-data model-train model-report docker-engine docker-engine-stop strategy docker-strategy docker-strategy-stop execution cancel-all demo-check docker-execution docker-execution-stop docker-cancel-all docker-demo-check docker-ingester docker-ingester-stop portfolio portfolio-check docker-portfolio docker-portfolio-stop docker-portfolio-check

help: ## List available targets
	@uv run --no-sync python -c "import re; [print(f'{m[0]:<19}{m[1]}') for m in re.findall(r'^([a-z-]+):.*?## (.*)$$', open('Makefile').read(), re.M)]"

install: ## Install Python and all dependencies into .venv, and the dashboard's into dashboard/node_modules
	uv sync --all-packages
	npm --prefix dashboard ci

up: ## Start Postgres/TimescaleDB and Redis; wait until healthy
	$(COMPOSE) up -d --wait

down: ## Stop containers (data volumes are kept)
	$(COMPOSE) down

ps: ## Show container status
	$(COMPOSE) ps

logs: ## Follow logs: make logs SERVICE=postgres
	$(COMPOSE) --profile app --profile ingester --profile signals --profile risk --profile engine --profile strategy --profile execution --profile portfolio logs -f --tail=200 $(SERVICE)

lint: ## Lint and check formatting (ruff)
	uv run python -m ruff check .
	uv run python -m ruff format --check .
	npm --prefix dashboard run lint

fmt: ## Auto-fix lint issues and format code
	uv run python -m ruff check --fix .
	uv run python -m ruff format .

typecheck: ## Static type check (mypy --strict)
	uv run python -m mypy
	npm --prefix dashboard run typecheck

test: ## Run the test suite (pytest)
	uv run python -m pytest
	npm --prefix dashboard test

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

risk: ## Run the risk engine in the foreground (Ctrl+C stops it)
	uv run python -m risk run

kill: ## Turn trading off for MODE and cancel every order now (resume it from the dashboard)
	uv run python -m risk kill
	uv run python -m execution cancel-all

engine: ## Run the weather model service in the foreground (Ctrl+C stops it)
	uv run python -m engine run

model-data: ## Download past forecasts, temperatures and prices into data/weather (15 minutes the first time)
	uv run python -m engine download

model-train: ## Fit the weather model to that data: make model-train VERSION=1.1.0
	uv run python -m engine train --version $(VERSION)

model-report: ## Score the weather model on days it hasn't learned from
	uv run python -m engine evaluate

strategy: ## Run the strategy service in the foreground (Ctrl+C stops it)
	uv run python -m strategy run

execution: ## Run the execution service in the foreground (Ctrl+C stops it and cancels its orders)
	uv run python -m execution run

cancel-all: ## Cancel every order for MODE now, without turning trading off
	uv run python -m execution cancel-all

demo-check: ## Run one order's whole life on the Kalshi DEMO exchange (needs a demo key)
	uv run python -m execution demo-check

portfolio: ## Run the profit and loss tracker in the foreground (Ctrl+C stops it)
	uv run python -m portfolio run

portfolio-check: ## Compare our profit and loss math with the Kalshi DEMO account (reads only)
	uv run python -m portfolio demo-check

api: ## Run the API backend in the foreground on http://localhost:8000 (Ctrl+C stops it)
	uv run python -m api run

openapi: ## Export the API's OpenAPI schema to docs/api/openapi.json, then the dashboard's types
	uv run python -m api openapi
	npm --prefix dashboard run types

dashboard: ## Run the dashboard dev server on http://localhost:3000 (needs `make api` running)
	npm --prefix dashboard run dev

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

docker-ingester: docker-build ## Start recording market data in the background (restarts itself)
	$(COMPOSE) --profile ingester up -d ingester

docker-ingester-stop: ## Stop the background ingester (order books are not recorded while stopped)
	$(COMPOSE) --profile ingester stop ingester

docker-signals: docker-build ## Start the signals service in the background (restarts itself)
	$(COMPOSE) --profile signals up -d signals

docker-signals-once: docker-build ## make signals-once, inside Docker
	$(TOOLS) python -m signals once

docker-signals-report: docker-build ## make signals-report, inside Docker: make docker-signals-report HOURS=48
	$(TOOLS) python -m signals report --hours $(HOURS)

docker-signals-stop: ## Stop the background signals service
	$(COMPOSE) --profile signals stop signals

docker-risk: docker-build ## Start the risk engine in the background (restarts itself)
	$(COMPOSE) --profile risk up -d risk

docker-risk-stop: ## Stop the background risk engine (nothing gets approved while it is off)
	$(COMPOSE) --profile risk stop risk

docker-kill: docker-build ## make kill, inside Docker
	$(TOOLS) python -m risk kill
	$(TOOLS) python -m execution cancel-all

docker-engine: docker-build ## Start the weather model service in the background (restarts itself)
	$(COMPOSE) --profile engine up -d engine

docker-engine-stop: ## Stop the weather model service (its predictions run out within 9 hours)
	$(COMPOSE) --profile engine stop engine

docker-strategy: docker-build ## Start the strategy service in the background (restarts itself)
	$(COMPOSE) --profile strategy up -d strategy

docker-strategy-stop: ## Stop the background strategy service (no new trades are requested)
	$(COMPOSE) --profile strategy stop strategy

docker-execution: docker-build ## Start the execution service in the background (restarts itself)
	$(COMPOSE) --profile execution up -d execution

docker-execution-stop: ## Stop the background execution service (cancels its waiting orders)
	$(COMPOSE) --profile execution stop execution

docker-cancel-all: docker-build ## make cancel-all, inside Docker
	$(TOOLS) python -m execution cancel-all

docker-demo-check: docker-build ## make demo-check, inside Docker
	$(TOOLS) python -m execution demo-check

docker-portfolio: docker-build ## Start the profit and loss tracker in the background (restarts itself)
	$(COMPOSE) --profile portfolio up -d portfolio

docker-portfolio-stop: ## Stop the background profit and loss tracker (buys stop within 5 minutes)
	$(COMPOSE) --profile portfolio stop portfolio

docker-portfolio-check: docker-build ## make portfolio-check, inside Docker
	$(TOOLS) python -m portfolio demo-check

docker-api-secret: docker-build ## Print a random API_SESSION_SECRET to paste into .env
	$(TOOLS) python -c "import secrets; print(secrets.token_urlsafe(48))"

docker-api: ## Start the API backend in the background on http://localhost:8000
	$(COMPOSE) --profile app up -d --build --wait api

docker-api-stop: ## Stop the background API backend
	$(COMPOSE) --profile app stop api

docker-dashboard: ## Start the API and the dashboard in the background; open http://localhost:3000
	$(COMPOSE) --profile app up -d --build --wait api dashboard

docker-dashboard-stop: ## Stop the background dashboard and API
	$(COMPOSE) --profile app stop dashboard api
