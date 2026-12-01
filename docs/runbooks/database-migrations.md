# Runbook: database migrations

The schema is created and changed only by Alembic migrations in `migrations/versions/`. The models in `libs/common/src/common/db/models.py` describe the same schema in code, and tests fail if the two disagree.

All commands run from the repo root. They work in PowerShell, cmd, Git Bash and Linux.

## Set up a local database

```bash
cp .env.example .env    # DATABASE_URL and POSTGRES_* must agree
make up                 # Postgres + TimescaleDB and Redis
make migrate            # upgrade to the latest migration
```

To check where a database is: `uv run python -m alembic current`. To list all migrations: `uv run python -m alembic history`.

## Roll back

```bash
make migrate-down                  # undo the most recent migration
uv run python -m alembic downgrade base      # undo everything (drops all tables and data)
```

Back up production data first (see the backup runbook, WP1.10). Downgrades drop tables.

## Change the schema

1. Edit the models in `libs/common/src/common/db/models.py`.
2. `make up`, then `make revision MSG="short description"`. Alembic writes a new file in `migrations/versions/` by comparing the models with your local database.
3. **Read and edit the generated file.** Autogenerate does not detect:
   - CHECK constraints,
   - triggers,
   - TimescaleDB calls (`create_hypertable`),
   - data changes.

   Add those by hand, and make `downgrade()` undo exactly what `upgrade()` does.
4. `make migrate`, then `make test`. The database tests start a throwaway TimescaleDB container, so Docker must be running. They check that:
   - every migration steps up and down,
   - autogenerate finds no remaining difference,
   - every constraint matches the models.
5. If the change alters a shared contract (a table other services use), write an ADR in `docs/adr/`.

## Troubleshooting

- **`DATABASE_URL is not set`:** create `.env` (`cp .env.example .env`) or set the variable.
- **`password authentication failed`:** Postgres keeps the password it was first created with, inside the `kalshi-trader_pgdata` volume, so a later change to `POSTGRES_PASSWORD` in `.env` doesn't apply. Either set it inside the database (`docker compose -f infra/docker-compose.yml exec postgres psql -U kalshi -c "ALTER USER kalshi WITH PASSWORD '...'"`), or, if the data is disposable, `make down` and `docker volume rm kalshi-trader_pgdata`.
- **Database tests fail with "need Docker":** start Docker Desktop. To run only the tests that need no database: `uv run python -m pytest -m "not integration"`.
