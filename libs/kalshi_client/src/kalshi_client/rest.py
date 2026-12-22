"""Async REST client for the Kalshi Trade API.

Every request is rate-limited (token buckets), signed (when a signer is set),
logged as a JSON line (never with headers), and checked. Errors become typed
exceptions from :mod:`kalshi_client.errors`.

Retries:

* 429 is always retried with backoff: Kalshi did not process the request.
* 5xx and transport errors are retried only for requests that are safe to
  repeat (reads and cancels). Order creation is never retried on those,
  because it may already have gone through; look it up by ``client_order_id``.

Only the current V2 order endpoints are used. The legacy ``/portfolio/orders``
write endpoints return ``410 Gone``.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote, urlsplit

import httpx

from common.config import Settings
from common.logs import get_logger
from kalshi_client.errors import (
    KalshiApiError,
    KalshiAuthError,
    KalshiNotFound,
    KalshiRateLimitError,
    KalshiTransportError,
)
from kalshi_client.models import (
    Balance,
    CancelOrderResponse,
    CreateOrderRequest,
    CreateOrderResponse,
    Event,
    EventsPage,
    ExchangeStatus,
    Fill,
    FillsPage,
    Market,
    MarketPosition,
    MarketsPage,
    Order,
    OrderGroup,
    OrderGroupCreated,
    OrderGroupsPage,
    OrdersPage,
    PositionsPage,
    RestOrderbook,
    Series,
    Settlement,
    SettlementsPage,
    Trade,
    TradesPage,
    format_count,
)
from kalshi_client.rate_limit import BASIC_TIER, Backoff, Sleep, TierLimits, TokenBucket
from kalshi_client.signer import Signer

__all__ = ["KalshiRestClient"]

log = get_logger(__name__)

DEFAULT_COST = 10
LIGHT_COST = 2  # cancel and get-order


def _seconds(ts: datetime | None) -> int | None:
    return None if ts is None else int(ts.timestamp())


@dataclass(frozen=True, slots=True)
class _Route:
    bucket: str  # "read", "write" or "balance"
    cost: int
    retry_safe: bool
    auth: bool = True


class KalshiRestClient:
    """Async client for one Kalshi environment (demo or production)."""

    def __init__(
        self,
        base_url: str,
        signer: Signer | None = None,
        *,
        limits: TierLimits = BASIC_TIER,
        http: httpx.AsyncClient | None = None,
        timeout: float = 10.0,
        max_retries: int = 4,
        backoff: Backoff | None = None,
        sleep: Sleep | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._root = urlsplit(self.base_url).path  # e.g. /trade-api/v2
        if not self._root.startswith("/trade-api/"):
            raise ValueError(f"base_url must end with the API root, got {base_url!r}")
        self._signer = signer
        self._http = http or httpx.AsyncClient(timeout=timeout)
        self._owns_http = http is None
        self._max_retries = max_retries
        self._backoff = backoff or Backoff()
        self._rng = rng or random.Random()  # jitter only, not security
        self._sleep: Sleep = sleep or asyncio.sleep
        self._buckets = {
            "read": TokenBucket(limits.read_per_second, sleep=self._sleep),
            "write": TokenBucket(limits.write_per_second, sleep=self._sleep),
            "balance": TokenBucket(limits.balance_per_second, sleep=self._sleep),
        }

    @classmethod
    def from_settings(cls, settings: Settings, **kwargs: Any) -> KalshiRestClient:
        """Build a client for ``settings.kalshi_env``, signed if a key is configured."""
        signer = None
        if settings.kalshi_key_id and settings.kalshi_private_key_path:
            signer = Signer.from_file(settings.kalshi_key_id, settings.kalshi_private_key_path)
        return cls(settings.kalshi_rest_url, signer, **kwargs)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    # ----------------------------------------------------------------- core request

    async def _request(
        self,
        method: str,
        path: str,
        route: _Route,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        if route.auth and self._signer is None:
            raise KalshiAuthError(401, "no_credentials", "no API key configured", path=path)
        full_path = self._root + path
        url = self.base_url + path
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        attempt = 0
        while True:
            await self._buckets[route.bucket].acquire(route.cost)
            headers = self._signer.headers(method, full_path) if route.auth and self._signer else {}
            started = time.perf_counter()
            try:
                response = await self._http.request(
                    method, url, params=clean_params or None, json=json, headers=headers
                )
            except httpx.TransportError as exc:
                log.warning(
                    "kalshi request failed", method=method, path=path, error=type(exc).__name__
                )
                if route.retry_safe and attempt < self._max_retries:
                    await self._sleep(self._backoff.delay(attempt, self._rng))
                    attempt += 1
                    continue
                raise KalshiTransportError(f"{method} {path}: {type(exc).__name__}: {exc}") from exc

            elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
            log.info(
                "kalshi request",
                method=method,
                path=path,
                status=response.status_code,
                ms=elapsed_ms,
                attempt=attempt,
            )
            status = response.status_code
            retryable = status == 429 or (status >= 500 and route.retry_safe)
            if retryable and attempt < self._max_retries:
                await self._sleep(self._retry_delay(response, attempt))
                attempt += 1
                continue
            if status >= 400:
                raise self._error(response, path)
            if status == 204 or not response.content:
                return None
            return response.json()

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        backoff = self._backoff.delay(attempt, self._rng)
        reset = response.headers.get("X-RateLimit-Reset")
        if response.status_code == 429 and reset:
            try:
                return max(backoff, float(reset))
            except ValueError:
                pass
        return backoff

    @staticmethod
    def _error(response: httpx.Response, path: str) -> KalshiApiError:
        code: str | None = None
        message = response.reason_phrase or "error"
        try:
            body = response.json()
            error = body.get("error", body) if isinstance(body, dict) else {}
            if isinstance(error, dict):
                code = error.get("code") or None
                message = error.get("message") or error.get("details") or message
        except ValueError:
            pass
        status = response.status_code
        cls: type[KalshiApiError]
        if status in (401, 403):
            cls = KalshiAuthError
        elif status == 404:
            cls = KalshiNotFound
        elif status == 429:
            cls = KalshiRateLimitError
        else:
            cls = KalshiApiError
        return cls(status, code, str(message), path=path)

    # ----------------------------------------------------------------- exchange and portfolio

    async def get_exchange_status(self) -> ExchangeStatus:
        data = await self._request(
            "GET", "/exchange/status", _Route("read", DEFAULT_COST, True, auth=False)
        )
        return ExchangeStatus.model_validate(data)

    async def get_balance(self) -> Balance:
        data = await self._request("GET", "/portfolio/balance", _Route("balance", 1, True))
        return Balance.model_validate(data)

    # ----------------------------------------------------------------- markets

    async def get_markets(
        self,
        *,
        status: str | None = None,
        series_ticker: str | None = None,
        event_ticker: str | None = None,
        tickers: list[str] | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> MarketsPage:
        params = {
            "status": status,
            "series_ticker": series_ticker,
            "event_ticker": event_ticker,
            "tickers": ",".join(tickers) if tickers else None,
            "limit": limit,
            "cursor": cursor,
        }
        data = await self._request(
            "GET", "/markets", _Route("read", DEFAULT_COST, True, auth=False), params=params
        )
        return MarketsPage.model_validate(data)

    async def iter_markets(self, **filters: Any) -> AsyncIterator[Market]:
        """All markets matching ``filters``, following the cursor across pages."""
        cursor: str | None = None
        while True:
            page = await self.get_markets(cursor=cursor, **filters)
            for market in page.markets:
                yield market
            if not page.cursor:
                return
            cursor = page.cursor

    async def get_market(self, ticker: str) -> Market:
        data = await self._request(
            "GET", f"/markets/{quote(ticker, safe='')}", _Route("read", DEFAULT_COST, True, False)
        )
        return Market.model_validate(data["market"])

    async def get_orderbook(self, ticker: str, depth: int | None = None) -> RestOrderbook:
        data = await self._request(
            "GET",
            f"/markets/{quote(ticker, safe='')}/orderbook",
            _Route("read", DEFAULT_COST, True, auth=False),
            params={"depth": depth},
        )
        return RestOrderbook.model_validate(data.get("orderbook_fp") or {})

    async def get_series(self, series_ticker: str) -> Series:
        data = await self._request(
            "GET",
            f"/series/{quote(series_ticker, safe='')}",
            _Route("read", DEFAULT_COST, True, auth=False),
        )
        return Series.model_validate(data["series"])

    async def get_events(
        self,
        *,
        series_ticker: str | None = None,
        status: str | None = None,
        with_nested_markets: bool = False,
        limit: int = 200,
        cursor: str | None = None,
    ) -> EventsPage:
        params = {
            "series_ticker": series_ticker,
            "status": status,
            "with_nested_markets": "true" if with_nested_markets else None,
            "limit": limit,
            "cursor": cursor,
        }
        data = await self._request(
            "GET", "/events", _Route("read", DEFAULT_COST, True, auth=False), params=params
        )
        return EventsPage.model_validate(data)

    async def iter_events(self, **filters: Any) -> AsyncIterator[Event]:
        """All events matching ``filters``, following the cursor across pages."""
        cursor: str | None = None
        while True:
            page = await self.get_events(cursor=cursor, **filters)
            for event in page.events:
                yield event
            if not page.cursor:
                return
            cursor = page.cursor

    async def get_trades(
        self,
        *,
        ticker: str | None = None,
        min_ts: datetime | None = None,
        max_ts: datetime | None = None,
        limit: int = 1000,
        cursor: str | None = None,
    ) -> TradesPage:
        """Public trades. Kalshi filters on whole Unix seconds (``min_ts`` inclusive)."""
        params = {
            "ticker": ticker,
            "min_ts": _seconds(min_ts),
            "max_ts": int(max_ts.timestamp()) if max_ts is not None else None,
            "limit": limit,
            "cursor": cursor,
        }
        data = await self._request(
            "GET", "/markets/trades", _Route("read", DEFAULT_COST, True, auth=False), params=params
        )
        return TradesPage.model_validate(data)

    async def iter_trades(self, **filters: Any) -> AsyncIterator[Trade]:
        """All public trades matching ``filters``, following the cursor across pages."""
        cursor: str | None = None
        while True:
            page = await self.get_trades(cursor=cursor, **filters)
            for trade in page.trades:
                yield trade
            if not page.cursor:
                return
            cursor = page.cursor

    # ----------------------------------------------------------------- orders (V2)

    async def create_order(self, order: CreateOrderRequest) -> CreateOrderResponse:
        """Place an order. Not retried on timeouts: its outcome would be unknown."""
        data = await self._request(
            "POST",
            "/portfolio/events/orders",
            _Route("write", DEFAULT_COST, retry_safe=False),
            json=order.to_body(),
        )
        return CreateOrderResponse.model_validate(data)

    async def cancel_order(self, order_id: str, market_ticker: str) -> CancelOrderResponse:
        """Cancel the unfilled remainder of an order. Safe to retry."""
        data = await self._request(
            "DELETE",
            f"/portfolio/events/orders/{quote(order_id, safe='')}",
            _Route("write", LIGHT_COST, retry_safe=True),
            params={"market_ticker": market_ticker},
        )
        return CancelOrderResponse.model_validate(data)

    async def get_order(self, order_id: str) -> Order:
        data = await self._request(
            "GET",
            f"/portfolio/orders/{quote(order_id, safe='')}",
            _Route("read", LIGHT_COST, retry_safe=True),
        )
        return Order.model_validate(data["order"])

    async def get_orders(
        self,
        *,
        ticker: str | None = None,
        status: str | None = None,
        min_ts: datetime | None = None,
        limit: int = 200,
        cursor: str | None = None,
    ) -> OrdersPage:
        """Our orders. Kalshi can't filter on ``client_order_id``; match it yourself."""
        params = {
            "ticker": ticker,
            "status": status,
            "min_ts": _seconds(min_ts),
            "limit": limit,
            "cursor": cursor,
        }
        data = await self._request(
            "GET", "/portfolio/orders", _Route("read", DEFAULT_COST, True), params=params
        )
        return OrdersPage.model_validate(data)

    async def iter_orders(self, **filters: Any) -> AsyncIterator[Order]:
        """All our orders matching ``filters``, following the cursor across pages."""
        cursor: str | None = None
        while True:
            page = await self.get_orders(cursor=cursor, **filters)
            for order in page.orders:
                yield order
            if not page.cursor:
                return
            cursor = page.cursor

    async def iter_fills(
        self, order_id: str | None = None, *, min_ts: datetime | None = None
    ) -> AsyncIterator[Fill]:
        """Our fills, following the cursor across pages: of one order, or all of them."""
        params = {"order_id": order_id, "min_ts": _seconds(min_ts), "limit": 200}
        async for data in self._pages("/portfolio/fills", params):
            for fill in FillsPage.model_validate(data).fills:
                yield fill

    async def iter_positions(
        self, *, settlement_status: str | None = None
    ) -> AsyncIterator[MarketPosition]:
        """What the account holds in each market. Kalshi leaves settled markets out
        unless ``settlement_status`` is ``"settled"`` or ``"all"``."""
        params = {"settlement_status": settlement_status, "limit": 200}
        async for data in self._pages("/portfolio/positions", params):
            for position in PositionsPage.model_validate(data).market_positions:
                yield position

    async def iter_settlements(
        self, *, min_ts: datetime | None = None
    ) -> AsyncIterator[Settlement]:
        """Markets that paid out while the account held them."""
        params = {"min_ts": _seconds(min_ts), "limit": 200}
        async for data in self._pages("/portfolio/settlements", params):
            for settlement in SettlementsPage.model_validate(data).settlements:
                yield settlement

    async def _pages(self, path: str, params: dict[str, Any]) -> AsyncIterator[Any]:
        """Every page of a signed listing."""
        cursor: str | None = None
        while True:
            data = await self._request(
                "GET", path, _Route("read", DEFAULT_COST, True), params={**params, "cursor": cursor}
            )
            yield data
            cursor = data.get("cursor")
            if not cursor:
                return

    # ----------------------------------------------------------------- order groups

    async def get_order_groups(self) -> tuple[OrderGroup, ...]:
        data = await self._request(
            "GET", "/portfolio/order_groups", _Route("read", DEFAULT_COST, True)
        )
        return OrderGroupsPage.model_validate(data).order_groups

    async def reset_order_group(self, group_id: str, exchange_index: int = 0) -> None:
        """Let a triggered group take orders again."""
        await self._request(
            "PUT",
            f"/portfolio/order_groups/{quote(group_id, safe='')}/reset",
            _Route("write", DEFAULT_COST, retry_safe=True),
            params={"exchange_index": exchange_index},
            json={},
        )

    async def create_order_group(
        self, contracts_limit: int, exchange_index: int = 0
    ) -> OrderGroupCreated:
        """An order group caps contracts filled over a rolling 15 s window.

        Going over the limit cancels the group's orders and blocks new ones until
        it is reset. It only takes orders for markets on its own exchange shard.
        """
        data = await self._request(
            "POST",
            "/portfolio/order_groups/create",
            _Route("write", DEFAULT_COST, retry_safe=False),
            json={
                "contracts_limit_fp": format_count(contracts_limit),
                "exchange_index": exchange_index,
            },
        )
        return OrderGroupCreated.model_validate(data)
