# Python tools image: runs migrations, the ingester and the API inside Docker.
#
# For machines where the local Python can't run, for example Windows with Smart
# App Control on, which blocks the unsigned .venv\Scripts\python.exe. Built and
# used by `make docker-migrate`, `make docker-seed` and `make docker-book-check`.
#
# The image holds code and dependencies only. .env and secrets/ are never copied
# in (see .dockerignore): settings come from the environment at run time, and the
# key file is mounted read-only.
FROM python:3.12.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH

RUN pip install --no-cache-dir uv==0.11.32

WORKDIR /app

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock ./
COPY libs/common/pyproject.toml libs/common/pyproject.toml
COPY libs/kalshi_client/pyproject.toml libs/kalshi_client/pyproject.toml
COPY libs/weather/pyproject.toml libs/weather/pyproject.toml
COPY services/api/pyproject.toml services/api/pyproject.toml
COPY services/engine/pyproject.toml services/engine/pyproject.toml
COPY services/execution/pyproject.toml services/execution/pyproject.toml
COPY services/ingester/pyproject.toml services/ingester/pyproject.toml
COPY services/portfolio/pyproject.toml services/portfolio/pyproject.toml
COPY services/risk/pyproject.toml services/risk/pyproject.toml
COPY services/signals/pyproject.toml services/signals/pyproject.toml
COPY services/strategy/pyproject.toml services/strategy/pyproject.toml
RUN uv sync --frozen --no-dev --all-packages --no-install-workspace

COPY alembic.ini ./
COPY migrations ./migrations
COPY libs ./libs
COPY services ./services
RUN uv sync --frozen --no-dev --all-packages

# Run as an unprivileged user.
RUN useradd --create-home --uid 10001 app
USER app

CMD ["python", "-m", "ingester", "run"]
