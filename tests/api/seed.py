"""Rows for API tests: one market with a book, and trading rows in paper and live."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from common.db.models import (
    DecisionRow,
    EventRow,
    FillRow,
    MarketRow,
    OrderbookSnapshotRow,
    OrderRow,
    PnlDailyRow,
    PositionRow,
    RawSignalRow,
    SeriesRow,
    SettlementRow,
)
from common.enums import Action, DecisionOutcome, MarketStatus, Mode, OrderStatus, Side
from common.money import Count, Money, Price, Probability
from tests.db.conftest import Database

TICKER = "KXHIGHNY-26DEC07-B45.5"
OTHER = "KXHIGHNY-26DEC07-B47.5"


def _catalog(session: Session, now: datetime) -> None:
    session.add(SeriesRow(ticker="KXHIGHNY", title="NYC high", fetched_at=now))
    session.flush()
    session.add(
        EventRow(
            event_ticker="KXHIGHNY-26DEC07",
            series_ticker="KXHIGHNY",
            title="NYC high on Dec 7",
            mutually_exclusive=True,
            fetched_at=now,
        )
    )
    session.flush()
    for ticker, status, close in (
        (TICKER, MarketStatus.OPEN, now + timedelta(hours=6)),
        (OTHER, MarketStatus.CLOSED, now + timedelta(hours=2)),
    ):
        session.add(
            MarketRow(
                ticker=ticker,
                event_ticker="KXHIGHNY-26DEC07",
                series_ticker="KXHIGHNY",
                title=f"High {ticker[-4:]}",
                status=status,
                close_time=close,
                rules_primary="Settles on the NWS climate report.",
                fetched_at=now,
            )
        )
    session.flush()
    for seq, age in ((1, 120), (2, 60)):
        session.add(
            OrderbookSnapshotRow(
                market_ticker=TICKER,
                received_ts=now - timedelta(seconds=age),
                seq=seq,
                yes_bids=[{"price": f"0.4{seq}00", "count": "10.00"}],
                no_bids=[{"price": "0.5500", "count": "5.00"}],
                best_yes_bid=Price(f"0.4{seq}"),
                best_yes_ask=Price("0.45"),
                best_no_bid=Price("0.55"),
                best_no_ask=Price(f"0.5{9 - seq}"),
            )
        )
    for i in range(3):
        session.add(
            RawSignalRow(
                signal_id=uuid.uuid4(),
                fetched_at=now - timedelta(minutes=10 * i),
                provider="nws",
                name="hourly_forecast" if i else "observation",
                subject="KNYC",
                valid_from=now,
                values={"temperature_f": 44 + i},
            )
        )


def _trades(session: Session, mode: Mode, now: datetime, n: int) -> None:
    for i in range(n):
        intent_id = uuid.uuid4()
        cid = uuid.uuid4()
        at = now - timedelta(minutes=i + 1)
        session.add(
            DecisionRow(
                decision_id=uuid.uuid4(),
                mode=mode,
                decided_at=at,
                strategy="fair_value",
                market_ticker=TICKER,
                outcome=DecisionOutcome.TRADE,
                reason="edge 5c after fees",
                model_probability=Probability("0.52"),
                price=Price("0.45"),
                fee=Money("0.02"),
                edge=Money("0.05"),
                intent_id=intent_id,
                intent={"count": "2"},
                correlation_id=cid,
            )
        )
        session.flush()
        session.add(
            OrderRow(
                client_order_id=cid,
                exchange_order_id=f"{mode}-ord-{i}",
                intent_id=intent_id,
                mode=mode,
                market_ticker=TICKER,
                side=Side.YES,
                action=Action.BUY,
                limit_price=Price("0.45"),
                count=Count(2),
                filled_count=Count(2) if i else Count(0),
                remaining_count=Count(0) if i else Count(2),
                post_only=True,
                status=OrderStatus.EXECUTED if i else OrderStatus.RESTING,
                correlation_id=cid,
                created_at=at,
                updated_at=at,
            )
        )
        session.flush()
        if i:
            session.add(
                FillRow(
                    fill_id=f"{mode}-fill-{i}",
                    client_order_id=cid,
                    exchange_order_id=f"{mode}-ord-{i}",
                    mode=mode,
                    market_ticker=TICKER,
                    side=Side.YES,
                    action=Action.BUY,
                    price=Price("0.45"),
                    count=Count(2),
                    fee=Money("0.0175"),
                    is_taker=False,
                    exchange_ts=at,
                    correlation_id=cid,
                )
            )
    session.add(
        DecisionRow(
            decision_id=uuid.uuid4(),
            mode=mode,
            decided_at=now - timedelta(seconds=30),
            strategy="fair_value",
            market_ticker=TICKER,
            outcome=DecisionOutcome.SKIP,
            reason="edge below margin",
            correlation_id=uuid.uuid4(),
        )
    )
    session.add(
        PositionRow(
            mode=mode,
            market_ticker=TICKER,
            position=Count(2 * (n - 1)),
            average_price=Price("0.45") if n > 1 else None,
            cost_basis=Money("0.90") * (n - 1),
            realized_pnl=Money("1.25"),
            fees_paid=Money("0.0350"),
            as_of=now,
        )
    )
    session.add(
        PositionRow(
            mode=mode,
            market_ticker=OTHER,
            position=Count(0),
            cost_basis=Money("0"),
            realized_pnl=Money("-0.50"),
            fees_paid=Money("0.0100"),
            as_of=now - timedelta(hours=1),
        )
    )
    session.add(
        SettlementRow(
            mode=mode,
            market_ticker=OTHER,
            result=Side.NO,
            settled_at=now - timedelta(hours=1),
            yes_count=Count(1),
            no_count=Count(0),
            revenue=Money("0"),
            fees=Money("0.01"),
            realized_pnl=Money("-0.50"),
        )
    )
    for back in range(3):
        session.add(
            PnlDailyRow(
                mode=mode,
                day=date(2026, 12, 7) - timedelta(days=back),
                starting_equity=Money("100"),
                ending_equity=Money(f"10{back}.50"),
                peak_equity=Money("102.50"),
                realized_pnl=Money("0.75"),
                unrealized_pnl=Money("0.10"),
                fees=Money("0.045"),
                trade_count=n,
                updated_at=now,
            )
        )


def seed(db: Database, now: datetime, *, paper_trades: int = 3, live_trades: int = 2) -> None:
    """Catalog rows, plus decisions, orders, fills, positions and P&L in paper and live."""
    with Session(db.engine) as session:
        _catalog(session, now)
        _trades(session, Mode.PAPER, now, paper_trades)
        _trades(session, Mode.LIVE, now, live_trades)
        session.commit()
