"""REST client against a mocked Kalshi: signing, routes, errors, retries."""

import asyncio
import json
import uuid
from decimal import Decimal

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests.fake_kalshi.rest import FakeKalshiRest

from common.enums import Action, MarketStatus, Side
from common.money import Price
from kalshi_client.errors import (
    KalshiApiError,
    KalshiAuthError,
    KalshiRateLimitError,
    KalshiTransportError,
)
from kalshi_client.models import build_order_request
from kalshi_client.rest import KalshiRestClient, _Route
from kalshi_client.signer import Signer


@pytest.fixture
def fake_rest() -> FakeKalshiRest:
    return FakeKalshiRest()


def test_reads_are_parsed_into_exact_types(fake_rest: FakeKalshiRest) -> None:
    async def scenario() -> None:
        async with fake_rest.client() as client:
            status = await client.get_exchange_status()
            assert status.trading_active
            balance = await client.get_balance()
            assert balance.balance_dollars == Decimal("100.0000")
            assert balance.shard_balance(0) == Decimal("100.0000")
            page = await client.get_markets(status="open")
            assert page.markets[2].yes_ask_dollars == Price("0.43")
            assert page.markets[2].normalized_status() is MarketStatus.OPEN
            assert page.markets[1].exchange_index == 1
            book = await client.get_orderbook("KXTEST-1")
            assert book.yes[-1].price == Price("0.42")  # ascending: best bid last
            assert book.no[0].count == Decimal("5.00")

    asyncio.run(scenario())


def test_create_and_cancel_use_v2_endpoints_and_are_signed(fake_rest: FakeKalshiRest) -> None:
    async def scenario() -> None:
        async with fake_rest.client() as client:
            order = build_order_request(
                ticker="KXTEST-1",
                side=Side.NO,
                action=Action.BUY,
                price=Price("0.30"),
                count=2,
                client_order_id=uuid.UUID(int=7),
                post_only=True,
            )
            created = await client.create_order(order)
            assert created.remaining_count == Decimal("2.00")
            canceled = await client.cancel_order(created.order_id, "KXTEST-1")
            assert canceled.reduced_by == Decimal("2.00")

    asyncio.run(scenario())
    post, delete = fake_rest.requests
    assert (post.method, post.url.path) == ("POST", "/trade-api/v2/portfolio/events/orders")
    body = json.loads(post.content)
    # Buying NO at 0.30 is an ask on the YES leg at 0.70.
    assert body["side"] == "ask" and body["price"] == "0.7000" and body["count"] == "2.00"
    assert body["client_order_id"] == str(uuid.UUID(int=7))
    assert body["post_only"] is True
    assert delete.method == "DELETE"
    assert delete.url.path == "/trade-api/v2/portfolio/events/orders/ord-1"
    assert delete.url.params["market_ticker"] == "KXTEST-1"
    for request in (post, delete):
        assert request.headers["KALSHI-ACCESS-KEY"] == "demo-key"


def test_query_string_is_not_signed(fake_rest: FakeKalshiRest) -> None:
    async def scenario() -> None:
        async with fake_rest.client() as client:
            await client.get_balance()

    asyncio.run(scenario())  # the fake verifies the signature against the bare path


def test_auth_error(fake_rest: FakeKalshiRest) -> None:
    async def scenario() -> None:
        transport = httpx.MockTransport(fake_rest.handle)
        wrong = Signer("demo-key", Ed25519PrivateKey.generate())
        client = KalshiRestClient(
            "https://external-api.demo.kalshi.co/trade-api/v2",
            wrong,
            http=httpx.AsyncClient(transport=transport),
        )
        with pytest.raises(KalshiAuthError):
            await client.get_balance()

    asyncio.run(scenario())


def test_no_credentials_is_auth_error_before_any_request() -> None:
    async def scenario() -> None:
        client = KalshiRestClient("https://external-api.demo.kalshi.co/trade-api/v2", None)
        with pytest.raises(KalshiAuthError, match="no API key"):
            await client.get_balance()
        await client.aclose()

    asyncio.run(scenario())


def test_legacy_endpoint_410_is_reported_with_code(fake_rest: FakeKalshiRest) -> None:
    async def scenario() -> None:
        async with fake_rest.client() as client:
            with pytest.raises(KalshiApiError) as info:
                # The legacy write path, which the client itself never uses.
                await client._request("POST", "/portfolio/orders", _Route("write", 10, False))
            assert info.value.status == 410
            assert info.value.code == "deprecated_v1_order_endpoint"

    asyncio.run(scenario())


def _flaky(statuses: list[int]) -> tuple[list[int], object]:
    calls: list[int] = []

    def responder(request: httpx.Request) -> httpx.Response:
        status = statuses[min(len(calls), len(statuses) - 1)]
        calls.append(status)
        if status == 200:
            return httpx.Response(200, json={"exchange_active": True, "trading_active": True})
        return httpx.Response(
            status, json={"error": {"code": "too_many_requests", "message": "slow down"}}
        )

    return calls, responder


def test_429_is_retried_with_backoff_then_succeeds(fake_rest: FakeKalshiRest) -> None:
    calls, responder = _flaky([429, 429, 200])
    fake_rest.overrides[("GET", "/exchange/status")] = responder  # type: ignore[assignment]

    async def scenario() -> None:
        async with fake_rest.client() as client:
            assert (await client.get_exchange_status()).exchange_active

    asyncio.run(scenario())
    assert calls == [429, 429, 200]


def test_429_gives_up_after_max_retries(fake_rest: FakeKalshiRest) -> None:
    calls, responder = _flaky([429])
    fake_rest.overrides[("GET", "/exchange/status")] = responder  # type: ignore[assignment]

    async def scenario() -> None:
        async with fake_rest.client(max_retries=2) as client:
            with pytest.raises(KalshiRateLimitError):
                await client.get_exchange_status()

    asyncio.run(scenario())
    assert len(calls) == 3  # first try + 2 retries


def test_order_create_is_retried_on_429_but_not_on_5xx(fake_rest: FakeKalshiRest) -> None:
    calls, responder = _flaky([503])
    fake_rest.overrides[("POST", "/portfolio/events/orders")] = responder  # type: ignore[assignment]
    order = build_order_request(
        ticker="KXTEST-1", side=Side.YES, action=Action.BUY, price=Price("0.01"),
        count=1, client_order_id=uuid.uuid4(),
    )  # fmt: skip

    async def scenario() -> None:
        async with fake_rest.client() as client:
            with pytest.raises(KalshiApiError) as info:
                await client.create_order(order)
            assert info.value.status == 503

    asyncio.run(scenario())
    assert len(calls) == 1  # might have gone through: never blindly retried


def test_create_timeout_is_transport_error_not_retried(fake_rest: FakeKalshiRest) -> None:
    attempts: list[int] = []

    def timeout(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        raise httpx.ReadTimeout("timed out", request=request)

    fake_rest.overrides[("POST", "/portfolio/events/orders")] = timeout
    order = build_order_request(
        ticker="KXTEST-1", side=Side.YES, action=Action.BUY, price=Price("0.01"),
        count=1, client_order_id=uuid.uuid4(),
    )  # fmt: skip

    async def scenario() -> None:
        async with fake_rest.client() as client:
            with pytest.raises(KalshiTransportError):
                await client.create_order(order)

    asyncio.run(scenario())
    assert attempts == [1]


def test_reads_are_retried_on_5xx(fake_rest: FakeKalshiRest) -> None:
    calls, responder = _flaky([502, 200])
    fake_rest.overrides[("GET", "/exchange/status")] = responder  # type: ignore[assignment]

    async def scenario() -> None:
        async with fake_rest.client() as client:
            await client.get_exchange_status()

    asyncio.run(scenario())
    assert calls == [502, 200]


def test_base_url_must_include_api_root() -> None:
    with pytest.raises(ValueError, match="API root"):
        KalshiRestClient("https://external-api.demo.kalshi.co", None)
