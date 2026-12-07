"""The committed OpenAPI schema matches the code (the dashboard's types come from it)."""

from pathlib import Path

from api.__main__ import openapi_json
from api.app import create_app

ROOT = Path(__file__).resolve().parents[3]
PUBLIC_PATHS = {"/health", "/auth/login", "/auth/logout", "/auth/session"}


def test_committed_schema_is_current() -> None:
    committed = (ROOT / "docs" / "api" / "openapi.json").read_text(encoding="utf-8")
    assert committed == openapi_json(), "run `make openapi` and commit docs/api/openapi.json"


def test_money_is_a_string_in_the_schema() -> None:
    schemas = create_app().openapi()["components"]["schemas"]
    fill = schemas["FillOut"]["properties"]
    assert fill["price"]["type"] == "string"
    assert fill["fee"]["type"] == "string"
    assert fill["count"]["type"] == "string"


def test_only_public_routes_skip_the_login_check() -> None:
    from fastapi.routing import APIRoute

    from api.deps import require_login

    app = create_app()
    for route in app.routes:
        if not isinstance(route, APIRoute) or route.path.startswith(("/docs", "/openapi")):
            continue
        guarded = any(dep.call is require_login for dep in route.dependant.dependencies)
        assert guarded != (route.path in PUBLIC_PATHS), route.path
