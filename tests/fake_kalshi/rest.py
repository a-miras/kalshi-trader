"""A mocked Kalshi REST API (httpx.MockTransport): no network, no real key.

Answers like Kalshi's demo REST API for the routes the client uses, verifies
request signatures, and records every request for assertions.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from kalshi_client.rest import KalshiRestClient
from kalshi_client.signer import Signer
from tests.fake_kalshi.server import FakeKalshiServer

DEMO = "https://external-api.demo.kalshi.co/trade-api/v2"


async def no_sleep(_: float) -> None:
    return None


@dataclass
class FakeKalshiRest:
    """Records requests, verifies signatures, and answers like Kalshi's demo API."""

    # A throwaway key generated per test; gitleaks mistakes the class name for a secret.
    key: Ed25519PrivateKey = field(default_factory=Ed25519PrivateKey.generate)  # gitleaks:allow
    requests: list[httpx.Request] = field(default_factory=list)
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    overrides: dict[tuple[str, str], Callable[[httpx.Request], httpx.Response]] = field(
        default_factory=dict
    )
    lag_reads: int = 0  # number of GET /portfolio/orders/{id} answers that 404 first
    series: dict[str, dict[str, Any]] = field(default_factory=dict)
    """``GET /series/{ticker}`` answers, keyed by series ticker."""
    events: list[dict[str, Any]] = field(default_factory=list)
    """``GET /events`` items, each with its nested ``markets``."""
    market_data: FakeKalshiServer | None = None
    """When set, order books and public trades come from this fake WebSocket server,
    so REST and WebSocket agree just as they do on the real exchange."""
    events_page_size: int = 200

    def signer(self) -> Signer:
        return Signer("demo-key", self.key)

    def client(self, **kwargs: Any) -> KalshiRestClient:
        transport = httpx.MockTransport(self.handle)
        return KalshiRestClient(
            DEMO,
            self.signer(),
            http=httpx.AsyncClient(transport=transport),
            sleep=no_sleep,
            **kwargs,
        )

    def _verify(self, request: httpx.Request) -> bool:
        ts = request.headers.get("KALSHI-ACCESS-TIMESTAMP")
        sig = request.headers.get("KALSHI-ACCESS-SIGNATURE")
        if not ts or not sig:
            return False
        message = f"{ts}{request.method}{request.url.path}".encode()
        try:
            self.key.public_key().verify(base64.b64decode(sig), message)
        except Exception:
            return False
        return True

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/trade-api/v2")
        for (method, prefix), responder in self.overrides.items():
            if request.method == method and path.startswith(prefix):
                return responder(request)
        public = path in ("/exchange/status", "/markets", "/events") or (
            path.startswith(("/markets/", "/series/")) and request.method == "GET"
        )
        if not public and not self._verify(request):
            return httpx.Response(401, json={"error": {"code": "unauthorized", "message": "bad"}})

        if path == "/exchange/status":
            return httpx.Response(200, json={"exchange_active": True, "trading_active": True})
        if path == "/portfolio/balance":
            # Like the real demo: the whole balance sits on exchange shard 0.
            return httpx.Response(
                200,
                json={
                    "balance": 10000,
                    "balance_dollars": "100.0000",
                    "balance_breakdown": [
                        {"exchange_index": 0, "balance": "100.0000"},
                        {"exchange_index": 1, "balance": "0.0000"},
                    ],
                },
            )
        if path.startswith("/series/"):
            ticker = path.split("/")[2]
            if ticker not in self.series:
                return httpx.Response(404, json={"error": {"code": "not_found", "message": ""}})
            return httpx.Response(200, json={"series": self.series[ticker]})
        if path == "/events":
            return self._events(request)
        if path == "/markets/trades":
            return self._trades(request)
        if (
            self.market_data is not None
            and path.startswith("/markets/")
            and path.endswith("/orderbook")
        ):
            return self._orderbook(path.split("/")[2])
        if path == "/markets":
            return httpx.Response(
                200,
                json={
                    "markets": [
                        {"ticker": "CHEAP", "event_ticker": "E", "status": "active",
                         "yes_ask_dollars": "0.0100", "new_field": 1, "exchange_index": 0},
                        {"ticker": "SHARD1", "event_ticker": "E", "status": "active",
                         "yes_ask_dollars": "0.5000", "exchange_index": 1},
                        {"ticker": "KXTEST-1", "event_ticker": "E", "status": "active",
                         "yes_bid_dollars": "0.4000", "yes_ask_dollars": "0.4300",
                         "exchange_index": 0},
                    ],
                    "cursor": "",
                },
            )  # fmt: skip
        if path.startswith("/markets/") and path.endswith("/orderbook"):
            return httpx.Response(
                200,
                json={"orderbook_fp": {"yes_dollars": [["0.4000", "25.00"], ["0.4200", "10.00"]],
                                       "no_dollars": [["0.5500", "5.00"]]}},
            )  # fmt: skip
        if path.startswith("/markets/"):
            ticker = path.split("/")[2]
            shard = 1 if ticker.startswith("SHARD1") else 0
            return httpx.Response(
                200,
                json={"market": {"ticker": ticker, "event_ticker": "E", "status": "active",
                                 "exchange_index": shard}},
            )  # fmt: skip
        if path == "/portfolio/events/orders" and request.method == "POST":
            body = json.loads(request.content)
            order_id = f"ord-{len(self.orders) + 1}"
            self.orders[order_id] = {**body, "status": "resting", "lag": self.lag_reads}
            return httpx.Response(
                201,
                json={"order_id": order_id, "client_order_id": body["client_order_id"],
                      "fill_count": "0.00", "remaining_count": body["count"], "ts_ms": 1},
            )  # fmt: skip
        if path.startswith("/portfolio/events/orders/") and request.method == "DELETE":
            order_id = path.rsplit("/", 1)[1]
            to_cancel = self.orders[order_id]
            to_cancel["status"] = "canceled"
            return httpx.Response(
                200, json={"order_id": order_id, "reduced_by": to_cancel["count"], "ts_ms": 2}
            )
        if path.startswith("/portfolio/orders/") and request.method == "GET":
            order_id = path.rsplit("/", 1)[1]
            order = self.orders.get(order_id)
            if order is None or order["lag"] > 0:
                if order is not None:
                    order["lag"] -= 1
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "nf"}})
            remaining = "0.00" if order["status"] == "canceled" else order["count"]
            return httpx.Response(
                200,
                json={"order": {
                    "order_id": order_id, "client_order_id": order["client_order_id"],
                    "user_id": "u", "ticker": order["ticker"], "status": order["status"],
                    "outcome_side": "yes" if order["side"] == "bid" else "no",
                    "book_side": order["side"], "type": "limit",
                    "yes_price_dollars": order["price"],
                    "no_price_dollars": "0.9900",
                    "fill_count_fp": "0.00", "remaining_count_fp": remaining,
                    "initial_count_fp": order["count"],
                    "taker_fees_dollars": "0.0000", "maker_fees_dollars": "0.0000",
                    "taker_fill_cost_dollars": "0.0000", "maker_fill_cost_dollars": "0.0000",
                }},
            )  # fmt: skip
        if path == "/portfolio/order_groups/create":
            return httpx.Response(201, json={"order_group_id": "og-1", "subaccount": 0})
        if path == "/portfolio/orders" and request.method == "POST":
            return httpx.Response(
                410, json={"error": {"code": "deprecated_v1_order_endpoint", "message": "gone"}}
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": path}})

    # ----------------------------------------------------------------- market data routes

    def _events(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        selected = [
            {**e, "markets": e.get("markets", []) if params.get("with_nested_markets") else []}
            for e in self.events
            if params.get("series_ticker") in (None, e["series_ticker"])
            and params.get("status") in (None, e.get("status", "open"))
        ]
        start = int(params.get("cursor") or 0)
        end = start + self.events_page_size
        cursor = str(end) if end < len(selected) else ""
        return httpx.Response(200, json={"events": selected[start:end], "cursor": cursor})

    def _orderbook(self, ticker: str) -> httpx.Response:
        assert self.market_data is not None
        truth = self.market_data.truth(ticker)

        def side(levels: dict[str, Decimal]) -> list[list[str]]:
            ordered = sorted(levels.items(), key=lambda kv: Decimal(kv[0]))
            return [[price, format(count, ".2f")] for price, count in ordered]

        return httpx.Response(
            200,
            json={
                "orderbook_fp": {"yes_dollars": side(truth["yes"]), "no_dollars": side(truth["no"])}
            },
        )

    def _trades(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        trades = self.market_data.trades if self.market_data is not None else []
        min_ts = int(params["min_ts"]) if "min_ts" in params else None
        selected = [
            {
                "trade_id": t.trade_id,
                "ticker": t.ticker,
                "count_fp": t.count,
                "yes_price_dollars": t.yes_price,
                "no_price_dollars": format(Decimal(1) - Decimal(t.yes_price), ".4f"),
                "taker_outcome_side": t.taker_side,
                "taker_book_side": "bid" if t.taker_side == "yes" else "ask",
                "created_time": datetime.fromtimestamp(t.ts_ms / 1000, UTC).isoformat(),
                "is_block_trade": False,
            }
            for t in reversed(trades)  # Kalshi lists newest first
            if params.get("ticker") in (None, t.ticker)
            and (min_ts is None or t.ts_ms // 1000 >= min_ts)
        ]
        return httpx.Response(200, json={"trades": selected, "cursor": ""})
