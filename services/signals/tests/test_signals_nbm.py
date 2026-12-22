"""The NBM and final-high providers."""

import asyncio
from datetime import UTC, date, datetime, timedelta

from tests.fake_nbm import FakeNbm

from common.protocols import SignalProvider
from kalshi_client.errors import KalshiTransportError
from kalshi_client.models import Market, MarketsPage
from signals.nbm import FinalHighProvider, NbmForecastProvider

CYCLE = datetime(2026, 12, 22, 19, tzinfo=UTC)
NOW = CYCLE + timedelta(minutes=75)
HIGHS = {"KNYC": [(48, 1), (62, 2), (65, 3)]}


def provider(fake: FakeNbm, *stations: str, now: datetime = NOW) -> NbmForecastProvider:
    return NbmForecastProvider(
        fake.archive(), stations or ("KNYC",), "*/10 * * * *", clock=lambda: now
    )


def test_stores_the_newest_run_once() -> None:
    fake = FakeNbm()
    fake.publish(CYCLE, HIGHS)
    p = provider(fake)
    assert isinstance(p, SignalProvider)

    async def scenario() -> None:
        (signal,) = await p.fetch(NOW)
        assert (signal.provider, signal.name, signal.subject) == ("nbm", "high_forecast", "KNYC")
        assert (signal.valid_from, signal.fetched_at) == (CYCLE, NOW)
        highs = signal.values["highs"]
        assert isinstance(highs, list) and isinstance(highs[0], dict)
        assert (highs[0]["day"], highs[0]["lead_hours"], highs[0]["mean"]) == ("2026-12-23", 29, 48)
        p.saved([("high_forecast", "KNYC", CYCLE)])
        asked = len(fake.requests)
        assert await p.fetch(NOW + timedelta(minutes=10)) == []
        assert len(fake.requests) == asked  # nothing new to ask for

    asyncio.run(scenario())
    assert p.errors == {}


def test_a_late_run_is_only_an_error_once_overdue() -> None:
    p = provider(FakeNbm())

    async def scenario() -> None:
        assert await p.fetch(NOW) == []
        assert p.errors == {}
        assert await p.fetch(CYCLE + timedelta(hours=3)) == []
        assert "KNYC" in p.errors

    asyncio.run(scenario())


def test_one_station_failing_does_not_stop_the_others() -> None:
    fake = FakeNbm()
    fake.publish(CYCLE, HIGHS)
    fake.failures = [503] * 4
    p = provider(fake, "KMIA", "KNYC")
    signals = asyncio.run(p.fetch(NOW))
    assert [s.subject for s in signals] == ["KNYC"]
    assert list(p.errors) == ["KMIA"]


class FakeKalshi:
    def __init__(self) -> None:
        self.down = False

    async def get_markets(
        self, *, status: str | None = None, series_ticker: str | None = None, limit: int = 100
    ) -> MarketsPage:
        if self.down:
            raise KalshiTransportError("no connection")
        assert status == "settled"
        event = f"{series_ticker}-26DEC21"
        return MarketsPage(
            markets=tuple(
                Market.model_validate(
                    {
                        "ticker": f"{event}-{i}",
                        "event_ticker": event,
                        "status": "finalized",
                        "expiration_value": "52.00",
                    }
                )
                for i in range(6)
            )
        )


def test_final_highs() -> None:
    kalshi = FakeKalshi()
    p = FinalHighProvider(kalshi, ("KNYC", "KLAX", "KSEA"), "20 * * * *", clock=lambda: NOW)
    new_york, los_angeles = asyncio.run(p.fetch(NOW))
    assert new_york.values["high_f"] == 52
    assert new_york.values["day"] == date(2026, 12, 21).isoformat()
    assert new_york.valid_from == datetime(2026, 12, 21, 5, tzinfo=UTC)
    assert los_angeles.valid_to == datetime(2026, 12, 22, 8, tzinfo=UTC)

    kalshi.down = True
    assert asyncio.run(p.fetch(NOW)) == []
    assert set(p.errors) == {"KNYC", "KLAX"}
