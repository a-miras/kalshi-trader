"""Plugin protocols: minimal fake plugins must satisfy them (checked by mypy and at runtime)."""

import asyncio
from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import uuid4

from common.domain import Market, SignalView
from common.enums import Action, DecisionOutcome, MarketStatus, Side
from common.events import Book, Decision, Intent, Position, Prediction, RawSignal
from common.money import Count, Money, Probability
from common.protocols import Model, SignalProvider, Strategy


class FakeProvider:
    name = "fake"
    schedule = "*/15 * * * *"

    async def fetch(self, now: datetime) -> list[RawSignal]:
        return [
            RawSignal(
                signal_id=uuid4(),
                provider=self.name,
                name="temp",
                subject="KNYC",
                fetched_at=now,
                valid_from=now,
                values={"temperature_f": 44},
            )
        ]


class FakeView:
    def __init__(self, as_of: datetime, signals: Sequence[RawSignal]) -> None:
        self._as_of = as_of
        self._signals = [s for s in signals if s.fetched_at <= as_of]

    @property
    def as_of(self) -> datetime:
        return self._as_of

    def latest(self, provider: str, name: str, subject: str) -> RawSignal | None:
        hits = self.history(
            provider, name, subject, datetime.min.replace(tzinfo=self._as_of.tzinfo)
        )
        return hits[-1] if hits else None

    def history(
        self, provider: str, name: str, subject: str, since: datetime
    ) -> Sequence[RawSignal]:
        return sorted(
            (
                s
                for s in self._signals
                if (s.provider, s.name, s.subject) == (provider, name, subject)
                and s.fetched_at >= since
            ),
            key=lambda s: s.fetched_at,
        )


class FakeModel:
    name = "fake_model"
    version = "1"

    def predict(self, market: Market, signals: SignalView, now: datetime) -> Prediction | None:
        sig = signals.latest("fake", "temp", "KNYC")
        if sig is None:
            return None
        return Prediction(
            prediction_id=uuid4(),
            market_ticker=market.ticker,
            model=self.name,
            model_version=self.version,
            probability=Probability("0.6"),
            as_of=sig.fetched_at,
            expires_at=now + timedelta(hours=1),
        )


class FakeStrategy:
    name = "fake_strategy"

    def on_prediction(self, p: Prediction, book: Book, pos: Position) -> list[Intent | Decision]:
        ask = book.best_yes_ask()
        if ask is None or p.probability.value <= ask.dollars:
            return [
                Decision(
                    decision_id=uuid4(),
                    strategy=self.name,
                    market_ticker=p.market_ticker,
                    outcome=DecisionOutcome.SKIP,
                    reason="no edge",
                    prediction_id=p.prediction_id,
                )
            ]
        intent = Intent(
            intent_id=uuid4(),
            strategy=self.name,
            market_ticker=p.market_ticker,
            side=Side.YES,
            action=Action.BUY,
            limit_price=ask,
            count=Count(1),
            post_only=False,
            prediction_id=p.prediction_id,
            model_probability=p.probability,
            expected_edge=Money.quantize(p.probability.value - ask.dollars),
            reason="edge",
        )
        decision = Decision(
            decision_id=uuid4(),
            strategy=self.name,
            market_ticker=p.market_ticker,
            outcome=DecisionOutcome.TRADE,
            reason="edge",
            intent_id=intent.intent_id,
        )
        return [intent, decision]

    def on_book(self, book: Book, pos: Position) -> list[Intent | Decision]:
        return []


def test_fakes_satisfy_protocols_statically_and_at_runtime() -> None:
    # The annotated assignments are the static (mypy) conformance check.
    provider: SignalProvider = FakeProvider()
    model: Model = FakeModel()
    strategy: Strategy = FakeStrategy()
    assert isinstance(provider, SignalProvider)
    assert isinstance(model, Model)
    assert isinstance(strategy, Strategy)
    assert not isinstance(object(), Strategy)


def test_plugins_compose_end_to_end(
    now: datetime, ticker: str, book: Book, position: Position
) -> None:
    signals = asyncio.run(FakeProvider().fetch(now))
    market = Market(
        ticker=ticker,
        event_ticker="KXHIGHNY-26DEC01",
        series_ticker="KXHIGHNY",
        title="High temp in NYC",
        status=MarketStatus.OPEN,
        close_time=now + timedelta(hours=6),
    )
    # The view hides signals fetched after its as_of time (no look-ahead).
    assert FakeView(now - timedelta(seconds=1), signals).latest("fake", "temp", "KNYC") is None

    prediction = FakeModel().predict(market, FakeView(now, signals), now)
    assert prediction is not None
    out = FakeStrategy().on_prediction(prediction, book, position)
    assert [type(x) for x in out] == [Intent, Decision]  # ask 0.45 < p 0.60
