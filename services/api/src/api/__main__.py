"""Command line: ``python -m api {run,openapi}``.

* ``run``: serve the API with uvicorn on ``API_HOST``:``API_PORT``.
* ``openapi [PATH]``: write the OpenAPI schema (default ``docs/api/openapi.json``),
  from which the dashboard generates its TypeScript types (``make openapi``).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from api.app import build_resources, create_app
from api.config import load_api_settings
from common.config import load_settings
from common.logs import configure_logging, get_logger

log = get_logger("api")

DEFAULT_SCHEMA_PATH = Path("docs/api/openapi.json")


def openapi_json() -> str:
    """The OpenAPI schema as stable, pretty-printed JSON."""
    return json.dumps(create_app().openapi(), indent=2, sort_keys=True) + "\n"


def _run() -> int:
    import uvicorn

    settings = load_settings()
    api_settings = load_api_settings()
    resources = build_resources(settings, api_settings)
    if api_settings.metrics_port:
        resources.metrics.serve(api_settings.metrics_port)
    log.info("api starting", host=api_settings.host, port=api_settings.port, mode=settings.mode)
    uvicorn.run(
        create_app(resources),
        host=api_settings.host,
        port=api_settings.port,
        log_config=None,  # structlog handles our logs; uvicorn's own stay quiet
        access_log=False,
        proxy_headers=True,
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="api", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="serve the API")
    export = commands.add_parser("openapi", help="write the OpenAPI schema")
    export.add_argument("path", nargs="?", type=Path, default=DEFAULT_SCHEMA_PATH)
    args = parser.parse_args(argv)

    configure_logging("api")
    if args.command == "openapi":
        args.path.parent.mkdir(parents=True, exist_ok=True)
        args.path.write_text(openapi_json(), encoding="utf-8")
        return 0
    return _run()


if __name__ == "__main__":
    sys.exit(main())
