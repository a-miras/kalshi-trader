"""Final highs from Kalshi's settled markets."""

from datetime import date
from typing import Any

from kalshi_client.models import Market
from weather.highs import final_highs


def market(event: str, number: int, value: Any) -> Market:
    return Market.model_validate(
        {
            "ticker": f"{event}-B{number}",
            "event_ticker": event,
            "status": "finalized",
            "expiration_value": value,
        }
    )


def test_one_high_per_event() -> None:
    found = final_highs(market("KXHIGHNY-26DEC21", n, "52.00") for n in range(6))
    assert [(h.city.station, h.day, h.high_f) for h in found] == [("KNYC", date(2026, 12, 21), 52)]


def test_unclear_values_are_left_out() -> None:
    assert not final_highs(
        [
            market("KXHIGHLAX-26OCT22", 1, "70° to 71°"),
            market("KXHIGHNY-26OCT22", 1, ""),
            market("KXHIGHMIA-26OCT22", 1, "80.50"),
            market("KXHIGHDEN-26OCT22", 1, "50.00"),
            market("KXHIGHDEN-26OCT22", 2, "51.00"),
            market("KXRAINNY-26OCT22", 1, "1.00"),
        ]
    )
