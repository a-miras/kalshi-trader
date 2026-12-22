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
    fills: list[dict[str, Any]] = field(default_factory=list)
    positions: list[dict[str, Any]] = field(default_factory=list)
    """``GET /portfolio/positions`` items."""
    settlements: list[dict[str, Any]] = field(default_factory=list)
    """``GET /portfolio/settlements`` items."""
    markets: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Fields to change in ``GET /markets/{ticker}`` answers, by ticker."""
    groups: dict[str, dict[str, Any]] = field(default_factory=dict)
    faults: list[str] = field(default_factory=list)
    """What goes wrong with the next order creations, one entry each: ``lost_answer``
    (it arrived, the answer didn't), ``lost_request``, ``error_after`` (a 503, but it
    was created), ``conflict`` (409 order_in_progress, but it was created), or ``ok``."""
    offers: dict[str, tuple[str, str]] = field(default_factory=dict)
    """Per ticker ``(YES price, count)`` that an immediate-or-cancel order fills at."""
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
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
                                 "exchange_index": shard, **self.markets.get(ticker, {})}},
            )  # fmt: skip
        if path == "/portfolio/events/orders" and request.method == "POST":
            return self._create(json.loads(request.content), request)
        if path.startswith("/portfolio/events/orders/") and request.method == "DELETE":
            order_id = path.rsplit("/", 1)[1]
            to_cancel = self.orders.get(order_id)
            if to_cancel is None or to_cancel["status"] != "resting":
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "nf"}})
            to_cancel["status"] = "canceled"
            left = Decimal(to_cancel["count"]) - self.filled(order_id)
            return httpx.Response(
                200, json={"order_id": order_id, "reduced_by": f"{left:.2f}", "ts_ms": 2}
            )
        if path == "/portfolio/orders" and request.method == "GET":
            return self._list_orders(request)
        if path == "/portfolio/fills":
            wanted = request.url.params.get("order_id")
            found = [f for f in self.fills if wanted in (None, f["order_id"])]
            return self._page(request, "fills", found)
        if path == "/portfolio/positions":
            return self._page(request, "market_positions", self.positions)
        if path == "/portfolio/settlements":
            return self._page(request, "settlements", self.settlements)
        if path.startswith("/portfolio/orders/") and request.method == "GET":
            order_id = path.rsplit("/", 1)[1]
            order = self.orders.get(order_id)
            if order is None or order["lag"] > 0:
                if order is not None:
                    order["lag"] -= 1
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "nf"}})
            return httpx.Response(200, json={"order": self._order_json(order_id)})
        if path == "/portfolio/order_groups/create":
            body = json.loads(request.content)
            group_id = f"og-{len(self.groups) + 1}"
            self.groups[group_id] = {
                "id": group_id,
                "is_auto_cancel_enabled": True,
                "contracts_limit_fp": body["contracts_limit_fp"],
                "exchange_index": body.get("exchange_index", 0),
                "triggered": False,
            }
            return httpx.Response(201, json={"order_group_id": group_id, "subaccount": 0})
        if path == "/portfolio/order_groups":
            return httpx.Response(200, json={"order_groups": list(self.groups.values())})
        if path.startswith("/portfolio/order_groups/") and path.endswith("/reset"):
            self.groups[path.split("/")[3]]["triggered"] = False
            return httpx.Response(200, json={})
        if path == "/portfolio/orders" and request.method == "POST":
            return httpx.Response(
                410, json={"error": {"code": "deprecated_v1_order_endpoint", "message": "gone"}}
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": path}})

    @staticmethod
    def _page(request: httpx.Request, name: str, items: list[dict[str, Any]]) -> httpx.Response:
        """Two per page, so clients have to follow the cursor."""
        start = int(request.url.params.get("cursor") or 0)
        cursor = str(start + 2) if start + 2 < len(items) else ""
        return httpx.Response(200, json={name: items[start : start + 2], "cursor": cursor})

    # ----------------------------------------------------------------- orders

    def filled(self, order_id: str) -> Decimal:
        return sum(
            (Decimal(f["count_fp"]) for f in self.fills if f["order_id"] == order_id), Decimal(0)
        )

    def fill(self, order_id: str, count: str, yes_price: str, *, taker: bool = False) -> None:
        """Someone trades with one of our orders."""
        order = self.orders[order_id]
        self.fills.append(
            {
                "fill_id": f"fill-{len(self.fills) + 1}",
                "order_id": order_id,
                "ticker": order["ticker"],
                "outcome_side": "yes" if order["side"] == "bid" else "no",
                "book_side": order["side"],
                "count_fp": count,
                "yes_price_dollars": yes_price,
                "is_taker": taker,
                "fee_cost": "0.0200" if taker else "0.0000",
                "created_time": self.clock().isoformat(),
            }
        )
        if self.filled(order_id) == Decimal(order["count"]):
            order["status"] = "executed"

    def _create(self, body: dict[str, Any], request: httpx.Request) -> httpx.Response:
        def error(status: int, code: str) -> httpx.Response:
            return httpx.Response(status, json={"error": {"code": code, "message": code}})

        fault = self.faults.pop(0) if self.faults else "ok"
        if fault == "lost_request":
            raise httpx.ConnectTimeout("never arrived", request=request)
        for other in self.orders.values():
            same = other["client_order_id"] == body["client_order_id"]
            # Like Kalshi: an id is only sure to be refused while its order is open.
            if same and other["status"] == "resting":
                return error(409, "order_already_exists")
        group = self.groups.get(body.get("order_group_id", ""))
        if "order_group_id" in body and group is None:
            return error(404, "order_group_not_found")
        if group is not None and group["triggered"]:
            return error(400, "exceeded_order_group_contracts_limit")
        order_id = f"ord-{len(self.orders) + 1}"
        self.orders[order_id] = {
            **body,
            "status": "resting",
            "lag": self.lag_reads,
            "created": self.clock(),
        }
        if body["time_in_force"] == "immediate_or_cancel":
            price, size = self.offers.get(body["ticker"], ("0.0000", "0.00"))
            count = min(Decimal(size), Decimal(body["count"]))
            if count > 0:
                self.fill(order_id, f"{count:.2f}", price, taker=True)
            if self.orders[order_id]["status"] == "resting":
                self.orders[order_id]["status"] = "canceled"
        if fault == "lost_answer":
            raise httpx.ReadTimeout("the answer was lost", request=request)
        if fault == "error_after":
            return error(503, "service_unavailable")
        if fault == "conflict":
            return error(409, "order_in_progress")
        filled = self.filled(order_id)
        taking = body["time_in_force"] == "immediate_or_cancel"
        remaining = Decimal(0) if taking else Decimal(body["count"]) - filled
        return httpx.Response(
            201,
            json={"order_id": order_id, "client_order_id": body["client_order_id"],
                  "fill_count": f"{filled:.2f}", "remaining_count": f"{remaining:.2f}",
                  "ts_ms": 1},
        )  # fmt: skip

    def _order_json(self, order_id: str) -> dict[str, Any]:
        order = self.orders[order_id]
        filled = self.filled(order_id)
        resting = order["status"] == "resting"
        return {
            "order_id": order_id, "client_order_id": order["client_order_id"],
            "user_id": "u", "ticker": order["ticker"], "status": order["status"],
            "outcome_side": "yes" if order["side"] == "bid" else "no",
            "book_side": order["side"], "type": "limit",
            "yes_price_dollars": order["price"], "no_price_dollars": "0.9900",
            "fill_count_fp": f"{filled:.2f}",
            "remaining_count_fp": f"{Decimal(order['count']) - filled if resting else 0:.2f}",
            "initial_count_fp": order["count"],
            "taker_fees_dollars": "0.0000", "maker_fees_dollars": "0.0000",
            "taker_fill_cost_dollars": "0.0000", "maker_fill_cost_dollars": "0.0000",
        }  # fmt: skip

    def _list_orders(self, request: httpx.Request) -> httpx.Response:
        """Two per page, so clients have to follow the cursor."""
        params = request.url.params
        found = []
        for order_id, order in self.orders.items():
            if order["lag"] > 0:
                order["lag"] -= 1
                continue
            if params.get("ticker", order["ticker"]) != order["ticker"]:
                continue
            if params.get("status", order["status"]) != order["status"]:
                continue
            if order["created"].timestamp() <= int(params.get("min_ts", 0)):
                continue
            found.append(self._order_json(order_id))
        start = int(params.get("cursor") or 0)
        more = start + 2 < len(found)
        return httpx.Response(
            200, json={"orders": found[start : start + 2], "cursor": str(start + 2) if more else ""}
        )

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
