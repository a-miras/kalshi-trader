"""The signals service: dedupe, keep-alive, storage failures, heartbeats, schedule."""

import asyncio
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from tests.fake_nws import STATIONS, FakeNws, gridpoint_properties, observation_properties

from common.bus import InMemoryPublisher
from common.enums import Mode
from common.events import RawSignal
from signals.nws import StationDirectory
from signals.providers import GridpointForecastProvider, ObservationProvider
from signals.service import RunResult, SignalsService, content_hash, seconds_until_next
from signals.store import CONTENT_HASH, InMemorySignalStore

T0 = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class StubProvider:
    """Returns whatever the test puts in ``next``."""

    name = "stub"

    def __init__(self, product: str, clock: Clock, keep_alive: timedelta | None = None) -> None:
        self.product = product
        self.schedule = "*/10 * * * *"
        self.keep_alive = keep_alive
        self.errors: dict[str, str] = {}
        self.next: list[dict[str, Any]] = []
        self.fail: Exception | None = None
        self.saved_calls: list[tuple[str, str, datetime]] = []
        self._clock = clock

    @property
    def job(self) -> str:
        return f"stub.{self.product}"

    def saved(self, stored: Iterable[tuple[str, str, datetime]]) -> None:
        self.saved_calls.extend(stored)

    async def fetch(self, now: datetime) -> list[RawSignal]:
        if self.fail is not None:
            raise self.fail
        return [
            RawSignal(
                signal_id=uuid4(),
                provider=self.name,
                name=self.product,
                subject=v.pop("subject", "KNYC"),
                fetched_at=self._clock(),
                valid_from=v.pop("valid_from", T0),
                values=v,
            )
            for v in (dict(item) for item in self.next)
        ]


def _service(
    providers: list[Any], store: InMemorySignalStore | None = None, clock: Clock | None = None
) -> tuple[SignalsService, InMemorySignalStore, InMemoryPublisher]:
    store = store or InMemorySignalStore()
    publisher = InMemoryPublisher()
    service = SignalsService(
        providers=providers,
        store=store,
        publisher=publisher,
        mode=Mode.PAPER,
        clock=clock or Clock(),
    )
    return service, store, publisher


def test_new_signals_are_stored_and_published_with_a_content_hash() -> None:
    clock = Clock()
    provider = StubProvider("forecast", clock)
    provider.next = [{"update_time": "a", "temp": 5}]
    service, store, publisher = _service([provider], clock=clock)
    assert asyncio.run(service.run_once(provider)) == 1
    [signal] = store.signals
    assert signal.values[CONTENT_HASH] == content_hash({"update_time": "a", "temp": 5})
    [envelope] = publisher.of_type("signal.raw")
    assert envelope.payload == signal
    assert envelope.source == "signals"
    assert provider.saved_calls == [("forecast", "KNYC", T0)]
    assert service.state["stub.forecast"].last_result is RunResult.OK


def test_repeats_are_skipped_but_changes_are_stored() -> None:
    clock = Clock()
    provider = StubProvider("observation", clock)
    provider.next = [{"temp": None, "qc": "Z"}]
    service, store, _ = _service([provider], clock=clock)

    async def scenario() -> None:
        assert await service.run_once(provider) == 1
        clock.advance(minutes=10)
        assert await service.run_once(provider) == 0  # same reading again
        clock.advance(minutes=10)
        provider.next = [{"temp": 5.6, "qc": "V"}]  # NWS filled in the QC'd value
        assert await service.run_once(provider) == 1
        clock.advance(hours=10)
        assert await service.run_once(provider) == 0  # no keep-alive for observations

    asyncio.run(scenario())
    assert [s.values["qc"] for s in store.signals] == ["Z", "V"]


def test_duplicates_within_one_fetch_are_stored_once() -> None:
    clock = Clock()
    provider = StubProvider("observation", clock)
    provider.next = [{"temp": 1}, {"temp": 1}]
    service, _store, _ = _service([provider], clock=clock)
    assert asyncio.run(service.run_once(provider)) == 1


def test_unchanged_forecasts_are_stored_again_after_keep_alive() -> None:
    clock = Clock()
    provider = StubProvider("forecast", clock, keep_alive=timedelta(hours=3))
    provider.next = [{"update_time": "a"}]
    service, store, _ = _service([provider], clock=clock)

    async def scenario() -> list[int]:
        stored = []
        for _ in range(8):  # every 30 minutes for 4 hours
            stored.append(await service.run_once(provider))
            clock.advance(minutes=30)
        return stored

    assert asyncio.run(scenario()) == [1, 0, 0, 0, 0, 0, 1, 0]
    assert [s.fetched_at for s in store.signals] == [T0, T0 + timedelta(hours=3)]


def test_a_failed_save_is_retried_on_the_next_run() -> None:
    clock = Clock()
    provider = StubProvider("forecast", clock)
    provider.next = [{"update_time": "a"}]
    store = InMemorySignalStore()
    store.fail_next = 1
    service, _, publisher = _service([provider], store, clock)

    async def scenario() -> None:
        assert await service.run_once(provider) == 0
        assert service.state["stub.forecast"].last_result is RunResult.FAILED
        assert "store" in service.state["stub.forecast"].detail
        assert publisher.of_type("signal.raw") == []
        assert provider.saved_calls == []
        clock.advance(minutes=30)
        assert await service.run_once(provider) == 1

    asyncio.run(scenario())
    assert len(store.signals) == 1


def test_fetch_errors_and_timeouts_fail_the_run_without_raising() -> None:
    clock = Clock()
    provider = StubProvider("forecast", clock)
    provider.fail = RuntimeError("boom")
    service, store, _ = _service([provider], clock=clock)
    assert asyncio.run(service.run_once(provider)) == 0
    assert service.state["stub.forecast"].last_result is RunResult.FAILED

    class Slow(StubProvider):
        async def fetch(self, now: datetime) -> list[RawSignal]:
            await asyncio.sleep(10)
            return []

    slow = Slow("slow", clock)
    service = SignalsService(
        providers=[slow],
        store=store,
        publisher=InMemoryPublisher(),
        mode=Mode.PAPER,
        fetch_timeout=0.01,
        clock=clock,
    )
    asyncio.run(service.run_once(slow))
    assert service.state["stub.slow"].last_result is RunResult.FAILED


def test_a_restart_does_not_store_repeats() -> None:
    clock = Clock()
    store = InMemorySignalStore()
    first = StubProvider("forecast", clock, keep_alive=timedelta(hours=3))
    first.next = [{"update_time": "a"}]
    service, _, _ = _service([first], store, clock)
    asyncio.run(service.run_once(first))

    clock.advance(minutes=30)
    second = StubProvider("forecast", clock, keep_alive=timedelta(hours=3))
    second.next = [{"update_time": "a"}]
    restarted, _, _ = _service([second], store, clock)

    async def scenario() -> None:
        assert await restarted.prime() == 1
        assert second.saved_calls == [("forecast", "KNYC", T0)]
        assert await restarted.run_once(second) == 0
        clock.advance(hours=3)
        assert await restarted.run_once(second) == 1  # keep-alive counts from the stored row

    asyncio.run(scenario())


def test_partial_runs_make_the_heartbeat_degraded() -> None:
    clock = Clock()
    provider = StubProvider("forecast", clock)
    provider.next = [{"update_time": "a", "subject": "KMDW"}]
    provider.errors = {"KNYC": "NwsError: gave up"}
    service, _store, publisher = _service([provider], clock=clock)

    async def scenario() -> None:
        await service.heartbeat()
        assert await service.run_once(provider) == 1
        await service.heartbeat()

    asyncio.run(scenario())
    assert service.state["stub.forecast"].last_result is RunResult.PARTIAL
    ok, degraded = (e.payload for e in publisher.of_type("heartbeat"))
    assert ok.status == "ok"
    assert degraded.status == "degraded"
    assert "KNYC: NwsError: gave up" in (degraded.detail or "")


def test_duplicate_jobs_are_refused() -> None:
    clock = Clock()
    with pytest.raises(ValueError, match="duplicate"):
        _service([StubProvider("a", clock), StubProvider("a", clock)])


def test_seconds_until_next_cron_time() -> None:
    assert seconds_until_next("*/10 * * * *", T0 + timedelta(minutes=3)) == 420
    # Exactly on a boundary (a run that finished instantly): wait for the next one.
    assert seconds_until_next("*/10 * * * *", T0) == 600
    assert seconds_until_next("0 * * * *", T0 + timedelta(minutes=59, seconds=59.5)) == 0.5


def test_run_fetches_everything_at_start_and_stops_cleanly() -> None:
    fake = FakeNws()
    start = datetime(2026, 12, 6, 17, 0, tzinfo=UTC)
    fake.gridpoints[STATIONS["KNYC"].gridpoint] = gridpoint_properties(T0, start)
    # This test runs on the real clock, so the reading must be recent.
    recent = datetime.now(UTC) - timedelta(minutes=9)
    fake.observations["KNYC"] = [observation_properties("KNYC", recent)]

    async def scenario() -> tuple[InMemorySignalStore, InMemoryPublisher]:
        async with fake.client() as client:
            directory = StationDirectory(client)
            providers = [
                GridpointForecastProvider(directory, ["KNYC"], "*/30 * * * *"),
                ObservationProvider(directory, ["KNYC"], "*/10 * * * *"),
            ]
            store = InMemorySignalStore()
            publisher = InMemoryPublisher()
            service = SignalsService(
                providers=providers, store=store, publisher=publisher, mode=Mode.PAPER
            )
            task = asyncio.create_task(service.run())
            for _ in range(200):
                if len(store.signals) == 2 and publisher.of_type("heartbeat"):
                    break
                await asyncio.sleep(0.01)
            service.stop()
            await asyncio.wait_for(task, 2)
            return store, publisher

    store, publisher = asyncio.run(scenario())
    assert sorted(s.name for s in store.signals) == ["gridpoint_forecast", "observation"]
    assert len(publisher.of_type("signal.raw")) == 2
