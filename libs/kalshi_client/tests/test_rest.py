"""REST client against a mocked Kalshi: signing, routes, errors, retries."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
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


def test_series_events_and_trades(fake_rest: FakeKalshiRest) -> None:
    fake_rest.series = {"KXHIGHNY": {"ticker": "KXHIGHNY", "title": "NYC high", "fee_type": "q"}}
    fake_rest.events = [
        {
            "event_ticker": f"KXHIGHNY-E{i}",
            "series_ticker": "KXHIGHNY",
            "title": f"Event {i}",
            "mutually_exclusive": True,
            "markets": [{"ticker": f"KXHIGHNY-E{i}-B1", "event_ticker": f"KXHIGHNY-E{i}",
                         "status": "active", "rules_secondary": "r2"}],
        }
        for i in range(3)
    ]  # fmt: skip
    fake_rest.events_page_size = 2

    async def scenario() -> None:
        async with fake_rest.client() as client:
            series = await client.get_series("KXHIGHNY")
            assert series.title == "NYC high"
            assert series.raw()["fee_type"] == "q"  # unknown fields are kept
            events = [
                e async for e in client.iter_events(series_ticker="KXHIGHNY", status="open",
                                                    with_nested_markets=True)
            ]  # fmt: skip
            assert [e.event_ticker for e in events] == ["KXHIGHNY-E0", "KXHIGHNY-E1", "KXHIGHNY-E2"]
            assert events[0].markets[0].rules_secondary == "r2"
            trades = [t async for t in client.iter_trades(ticker="KXHIGHNY-E0-B1")]
            assert trades == []
        params = [r.url.params for r in fake_rest.requests if r.url.path.endswith("/events")]
        assert params[0]["with_nested_markets"] == "true" and params[1]["cursor"] == "2"

    asyncio.run(scenario())


def test_trade_model_and_min_ts_in_seconds(fake_rest: FakeKalshiRest) -> None:
    from datetime import UTC, datetime

    from kalshi_client.models import Trade

    trade = Trade.model_validate(
        {"trade_id": "t", "ticker": "X", "count_fp": "1.50", "yes_price_dollars": "0.4000",
         "taker_side": "no", "created_time": "2026-12-01T11:00:00Z"}
    )  # fmt: skip
    assert trade.count_fp == Decimal("1.50") and trade.taker() is Side.NO
    with pytest.raises(ValueError, match="no taker side"):
        trade.model_copy(update={"taker_side": None}).taker()

    async def scenario() -> None:
        async with fake_rest.client() as client:
            await client.get_trades(ticker="X", min_ts=datetime(2026, 12, 1, 11, 0, 0, 900000, UTC))
        (request,) = [r for r in fake_rest.requests if r.url.path.endswith("/markets/trades")]
        assert request.url.params["min_ts"] == "1796122800"  # whole seconds, not ms

    asyncio.run(scenario())


def test_the_whole_account_is_listed_across_pages(fake_rest: FakeKalshiRest) -> None:
    fake_rest.positions = [
        {
            "ticker": f"M-{n}",
            "position_fp": "-3.00",
            "fees_paid_dollars": "0.0500",
            "realized_pnl_dollars": "1.2500",
            "market_exposure_dollars": "0.9000",
        }
        for n in range(5)
    ]
    fake_rest.settlements = [
        {
            "ticker": f"M-{n}",
            "market_result": "no",
            "revenue": 300,
            "fee_cost": "0.0500",
            "settled_time": "2026-12-22T13:08:03.89967Z",
        }
        for n in range(3)
    ]

    async def scenario() -> None:
        async with fake_rest.client() as client:
            positions = [p async for p in client.iter_positions(settlement_status="all")]
            assert [p.ticker for p in positions] == [f"M-{n}" for n in range(5)]
            assert positions[0].position_fp == Decimal(-3)
            assert fake_rest.requests[0].url.params["settlement_status"] == "all"
            since = datetime(2026, 12, 20, tzinfo=UTC)
            settlements = [s async for s in client.iter_settlements(min_ts=since)]
            assert (len(settlements), settlements[0].revenue) == (3, 300)
            assert fake_rest.requests[-1].url.params["min_ts"] == str(int(since.timestamp()))
            assert [f async for f in client.iter_fills()] == []

    asyncio.run(scenario())


def test_orders_and_fills_are_listed_across_pages(fake_rest: FakeKalshiRest) -> None:
    async def scenario() -> None:
        async with fake_rest.client() as client:
            for n in range(5):
                await client.create_order(
                    build_order_request(
                        ticker="KXTEST-1",
                        side=Side.YES,
                        action=Action.BUY,
                        price=Price("0.30"),
                        count=2,
                        client_order_id=uuid.UUID(int=n),
                    )
                )
            assert len([o async for o in client.iter_orders(ticker="KXTEST-1")]) == 5
            assert [o async for o in client.iter_orders(ticker="OTHER")] == []
            fake_rest.fill("ord-2", "1.50", "0.3000")
            [fill] = [f async for f in client.iter_fills("ord-2")]
            assert (fill.count_fp, fill.yes_price_dollars) == (Decimal("1.50"), Price("0.30"))
            assert fill.is_taker is False

    asyncio.run(scenario())


def test_order_groups(fake_rest: FakeKalshiRest) -> None:
    async def scenario() -> None:
        async with fake_rest.client() as client:
            created = await client.create_order_group(100, exchange_index=1)
            [group] = await client.get_order_groups()
            assert (group.id, group.exchange_index) == (created.order_group_id, 1)
            assert group.contracts_limit_fp == Decimal(100)
            fake_rest.groups[group.id]["triggered"] = True
            await client.reset_order_group(group.id, 1)
            assert fake_rest.groups[group.id]["triggered"] is False

    asyncio.run(scenario())
    assert fake_rest.requests[-1].method == "PUT"
