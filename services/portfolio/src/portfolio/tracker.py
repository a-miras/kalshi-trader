"""The tracker: keeps positions, settlements and the account value up to date.

* :meth:`Tracker.refresh` replays all fills, saves positions and, if the figures can
  be trusted, today's ``pnl_daily`` row.
* :meth:`Tracker.check` looks for market results and checks our records: against each
  other, and in demo mode against Kalshi's.

**Trust.** Nothing is trusted until a first check passes. After that, a check has to
find the same problem twice in a row, because Kalshi's lists and ours can be a moment
apart. While the figures aren't trusted ``pnl_daily`` isn't updated, and the risk
engine rejects buys once it is 5 minutes old. Sells still work.

**What open contracts are worth.** The best bid for the side held, which is what
selling would bring. Once a market stops trading its book empties, so the last book
from before the close counts until the result is final.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

from common.enums import AlertSeverity, MarketStatus, Mode, Side, Source
from common.events import Alert, Book, Envelope, Payload, new_envelope
from common.logs import get_logger
from common.money import Money
from kalshi_client.errors import KalshiError
from kalshi_client.models import Market
from kalshi_client.rest import KalshiRestClient
from portfolio.checks import (
    Problem,
    check_fills,
    check_orders,
    check_positions,
    check_settlements,
    check_totals,
)
from portfolio.config import PortfolioSettings
from portfolio.ledger import MarketLedger, Result, Trade, build, totals
from portfolio.metrics import Metrics
from portfolio.store import MarketFacts, PortfolioStore, PortfolioTx, Quote

__all__ = ["StartingCashError", "Tracker"]

log = get_logger(__name__)

Clock = Callable[[], datetime]
Events = list[Envelope[Any]]
_TRADING = (MarketStatus.UNOPENED, MarketStatus.OPEN, MarketStatus.PAUSED)
_ZERO = Decimal(0)
_WINDOW_MARGIN = timedelta(minutes=1)
"""Kalshi filters on whole seconds, so only compare what is well inside the window."""
_SHOWN = 5
"""How many problems an alert lists."""


class StartingCashError(Exception):
    """The configured starting cash isn't what this account started with."""


class Tracker:
    """Not safe to call concurrently: the service runs it from one task."""

    def __init__(
        self,
        *,
        store: PortfolioStore,
        config: PortfolioSettings,
        results: KalshiRestClient,
        account: KalshiRestClient | None,
        metrics: Metrics | None = None,
        clock: Clock = lambda: datetime.now(UTC),
    ) -> None:
        """``results`` reads markets from the exchange our prices come from. ``account``
        reads our orders' account; None in paper mode, which has none."""
        if (account is None) != (store.mode is Mode.PAPER):
            raise ValueError("every mode but paper needs the Kalshi account")
        self._store = store
        self.mode = store.mode
        self._config = config
        self._results_client = results
        self._account = account
        self.metrics = metrics or Metrics()
        self.clock = clock
        self.problems: dict[str, str] = {"check": "records not checked yet"}
        """What isn't working, for the heartbeat."""
        self.trusted = False
        self._suspects: set[str] = set()
        self._alerted = False
        self._unusual: set[str] = set()
        self._books: dict[str, tuple[datetime, Quote]] = {}
        self._quotes: dict[str, Quote] = {}
        self._starting_cash: Money | None = None
        self._trades: dict[str, Trade] = {}
        self._ledgers: dict[str, MarketLedger] = {}
        self._results: dict[str, Result] = {}
        self._facts: dict[str, MarketFacts] = {}
        self._marks: dict[str, Decimal] = {}

    # ----------------------------------------------------------------- books

    def note_book(self, book: Book) -> None:
        """Remember the newest book of a market. An empty one says nothing about value."""
        quote = Quote(book.best_yes_bid(), book.best_no_bid())
        if quote.yes_bid is None and quote.no_bid is None:
            return
        last = self._books.get(book.market_ticker)
        if last is None or book.received_ts > last[0]:
            self._books[book.market_ticker] = (book.received_ts, quote)

    async def _mark(self, tx: PortfolioTx, ledger: MarketLedger) -> Decimal | None:
        """Dollars per contract held, or None if no price was ever seen."""
        facts = self._facts[ledger.market]
        newest = self._books.get(ledger.market)
        if newest and newest[0] < facts.close_time and facts.status in _TRADING:
            self._quotes[ledger.market] = newest[1]
        elif ledger.market not in self._quotes:
            stored = await tx.last_quote(ledger.market, facts.close_time)
            if stored is None:
                return None
            self._quotes[ledger.market] = stored
        quote = self._quotes[ledger.market]
        bid = quote.yes_bid if ledger.side is Side.YES else quote.no_bid
        return bid.dollars if bid is not None else _ZERO

    # ----------------------------------------------------------------- starting cash

    async def start(self) -> None:
        """Record the starting cash on the first run, or load it. Raises
        :class:`StartingCashError` if paper mode is configured with another amount."""
        if self._starting_cash is not None:
            return
        async with self._store.begin() as tx:
            stored = await tx.starting_cash()
            if self._account is None:
                wanted = self._config.paper_starting_cash
                if stored is None:
                    await tx.record_starting_cash(wanted, self.clock())
                    stored = wanted
                elif stored != wanted:
                    raise StartingCashError(
                        f"this paper account started with ${stored}, but "
                        f"PORTFOLIO_PAPER_STARTING_CASH is ${wanted}. Set it back to {stored}."
                    )
        if stored is None:
            stored = await self._demo_starting_cash()
        self._starting_cash = stored

    async def _demo_starting_cash(self) -> Money:
        """Kalshi's balance now, with what our own fills did to it undone."""
        assert self._account is not None
        balance = await self._account.get_balance()
        cash = balance.balance_dollars
        now_cash = Money.from_cents(balance.balance) if cash is None else Money.quantize(cash)
        async with self._store.begin() as tx:
            stored = await tx.starting_cash()
            if stored is not None:
                return stored
            ledgers = build((await tx.trades()).values(), await tx.results()).values()
            moved = sum((x.realized - x.cost - x.fees for x in ledgers), _ZERO)
            amount = now_cash - Money.quantize(moved)
            await tx.record_starting_cash(amount, self.clock())
        return amount

    # ----------------------------------------------------------------- refresh

    async def refresh(self, new_results: Mapping[str, Result] | None = None) -> Events:
        """Work everything out again and save it. Returns the positions that changed."""
        await self.start()
        assert self._starting_cash is not None
        now = self.clock()
        async with self._store.begin() as tx:
            trades = await tx.trades()
            results = await tx.results()
            fresh = {k: v for k, v in (new_results or {}).items() if k not in results}
            results |= fresh
            ledgers = build(trades.values(), results)
            held = {m: x for m, x in ledgers.items() if x.net != 0}
            self._facts = await tx.markets(held)
            marks = {}
            for market, ledger in held.items():
                mark = await self._mark(tx, ledger)
                if mark is not None:
                    marks[market] = mark
            changed = await tx.save_positions(ledgers)
            if fresh or changed:
                await tx.save_settlements(ledgers, results)
            figures = None
            if self.trusted:
                day = now.astimezone(UTC).date()
                sums = totals(ledgers, marks)
                figures = await tx.save_day(day, self._starting_cash, sums, now)
        self._trades, self._results = trades, results
        self._ledgers, self._marks = ledgers, marks
        self._quotes = {m: q for m, q in self._quotes.items() if m in held}

        unpriced = sorted(held.keys() - marks.keys())
        self._note("prices", f"no price yet for {', '.join(unpriced)}" if unpriced else None)
        self.metrics.open_positions.set(len(held))
        self.metrics.trusted.set(self.trusted)
        if figures is not None:
            self.metrics.equity.set(float(figures.equity.amount))
        for market, result in fresh.items():
            self.metrics.settlements.labels(result.side.value).inc()
            log.info(
                "market settled",
                market=market,
                result=result.side.value,
                realized=str(Money.quantize(ledgers[market].realized)),
            )
        return self._events(changed)

    # ----------------------------------------------------------------- check

    async def check(self) -> Events:
        """Settle finished markets, then check our records. Call after a refresh."""
        alerts, results = await self._find_results()
        events = self._events(alerts)
        if results:
            events += await self.refresh(results)
        try:
            found = await self._compare()
        except KalshiError as exc:
            self.metrics.checks.labels("error").inc()
            self._note("check", f"records not checked: {type(exc).__name__}")
            log.error("records not checked", error=repr(exc))
            return events
        self.metrics.checks.labels("mismatch" if found else "ok").inc()
        return events + self._events(self._judge(found))

    def _judge(self, found: list[Problem]) -> list[Payload]:
        for problem in found:
            log.error("records don't agree", problem=problem.text)
        keys = {p.key for p in found}
        repeated = keys & self._suspects
        self._suspects = keys
        self._note("check", f"{len(found)} records don't agree" if found else None)
        if not found:
            recovered, self._alerted = self._alerted, False
            self.trusted = True
            if not recovered:
                return []
            return [
                Alert(
                    severity=AlertSeverity.INFO,
                    title=f"Profit and loss figures agree again ({self.mode.value})",
                    message="The account value is being updated, so buying can go on.",
                    dedupe_key=f"portfolio.mismatch.{self.mode.value}",
                )
            ]
        if self.trusted and not repeated:
            return []
        self.trusted = False
        if self._alerted:
            return []
        self._alerted = True
        shown = "; ".join(p.text for p in found[:_SHOWN])
        more = f"; and {len(found) - _SHOWN} more" if len(found) > _SHOWN else ""
        return [
            Alert(
                severity=AlertSeverity.CRITICAL,
                title=f"Profit and loss figures don't agree ({self.mode.value})",
                message=(
                    f"{shown}{more}. The account value is no longer updated, so new buys "
                    "stop within 5 minutes."
                ),
                dedupe_key=f"portfolio.mismatch.{self.mode.value}",
            )
        ]

    async def _compare(self) -> list[Problem]:
        async with self._store.begin() as tx:
            found = check_orders(await tx.order_fills())
            orders = await tx.exchange_orders() if self._account is not None else set()
        found += check_totals(self._trades.values(), self._results, self._ledgers, self._marks)
        if self._account is None:
            return found
        since = self.clock() - timedelta(days=self._config.fill_lookback_days)
        inside = since + _WINDOW_MARGIN
        fills = [f async for f in self._account.iter_fills(min_ts=since)]
        found += check_fills(self._trades, orders, fills, inside)
        found += check_positions(self._ledgers, [p async for p in self._account.iter_positions()])
        paid = [s async for s in self._account.iter_settlements(min_ts=since)]
        return found + check_settlements(self._ledgers, self._results, paid, inside)

    # ----------------------------------------------------------------- results

    async def _find_results(self) -> tuple[list[Payload], dict[str, Result]]:
        """Ask Kalshi about every market we hold that has stopped trading.

        The ingester can't tell us: it stops following an event once it is no longer
        open, and weather results come hours after the close.
        """
        now = self.clock()
        alerts: list[Payload] = []
        results: dict[str, Result] = {}
        failed = []
        for market, facts in self._facts.items():
            if facts.status in _TRADING and now < facts.close_time:
                continue
            try:
                answer = await self._results_client.get_market(market)
                status = answer.normalized_status()
            except (KalshiError, ValueError) as exc:
                failed.append(market)
                self.metrics.errors.labels("results").inc()
                log.error("no result for a market", market=market, error=repr(exc))
                continue
            if status is not MarketStatus.SETTLED:
                continue
            side = _result(answer)
            if side is not None:
                results[market] = Result(side, answer.settlement_ts or now)
            elif market not in self._unusual:
                self._unusual.add(market)
                self.metrics.settlements.labels("unusual").inc()
                alerts.append(self._unusual_alert(answer))
        self._note("results", f"no answer about {', '.join(failed)}" if failed else None)
        waiting = sorted(self._unusual & self._facts.keys())
        self._note("unusual", f"settle by hand: {', '.join(waiting)}" if waiting else None)
        return alerts, results

    def _unusual_alert(self, market: Market) -> Alert:
        return Alert(
            severity=AlertSeverity.CRITICAL,
            title=f"Unusual settlement ({self.mode.value})",
            message=(
                f"{market.ticker} settled as {market.result or 'nothing'} at "
                f"${market.settlement_value_dollars} per YES contract, which can't be recorded "
                "yet. The position stays open at its last price until someone handles it."
            ),
            dedupe_key=f"portfolio.unusual.{market.ticker}",
        )

    # ----------------------------------------------------------------- helpers

    def _note(self, name: str, problem: str | None) -> None:
        if problem is None:
            self.problems.pop(name, None)
        else:
            self.problems[name] = problem

    def _events(self, payloads: list[Any]) -> Events:
        correlation_id, now = uuid4(), self.clock()
        return [
            new_envelope(
                p, source=Source.PORTFOLIO, mode=self.mode, correlation_id=correlation_id, ts=now
            )
            for p in payloads
        ]


def _result(market: Market) -> Side | None:
    """Yes or no, if that is what the market paid. None for anything else."""
    if market.result not in ("yes", "no"):
        return None
    side = Side(market.result)
    paid = market.settlement_value_dollars
    return side if paid is None or paid == (1 if side is Side.YES else 0) else None
