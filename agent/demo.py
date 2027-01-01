"""
demo.py — Three paper orders on real RELIANCE prices, from idea to record.

    python -m agent.demo            uses a temporary folder
    python -m agent.demo my-folder  keeps the two database files so you can open them

No login, no internet and no real orders. The prices are NSE's for 28, 30 and 31 December
2026. follow() stands in for the order manager until that is built.
"""
import sys
import tempfile
from datetime import date, datetime, time
from pathlib import Path

from agent.broker import Broker, BrokerStatus
from agent.journal import AccountDay, AlreadyRecorded, Journal
from agent.models import (
    IST, Candle, Mode, Order, OrderState, RunKind, Side, TradeIdea, paise, rupees,
)
from agent.paper_broker import PaperBroker

RELIANCE = "2885"
STARTING_CASH = paise("50000")

# (evening the rule runs, day it trades, side, limit, prices on the trading day)
DAYS = [
    (date(2026, 12, 24), date(2026, 12, 28), Side.BUY, "1235", ("1228.00", "1237.70", "1220.10", "1230.40")),
    (date(2026, 12, 29), date(2026, 12, 30), Side.SELL, "1240", ("1223.00", "1231.90", "1201.00", "1220.70")),
    (date(2026, 12, 30), date(2026, 12, 31), Side.SELL, "1215", ("1220.70", "1231.00", "1213.20", "1231.00")),
]


class SetClock:
    """A clock we move by hand, so old days can be replayed."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 24, tzinfo=IST)

    def __call__(self) -> datetime:
        return self.now

    def move_to(self, day: date, hour: int, minute: int) -> None:
        self.now = datetime.combine(day, time(hour, minute), IST)


def follow(order: Order, journal: Journal, broker: Broker) -> None:
    """Ask the broker what happened and write it down."""
    seen = broker.find(order.client_id)
    for fill in seen.fills:
        journal.record_fill(order.client_id, fill)
    state = OrderState.FILLED if seen.status is BrokerStatus.FILLED else OrderState.NOT_FILLED
    journal.record_event(order.client_id, state, seen.reason, seen.broker_order_id)


def run(folder: Path) -> tuple[Journal, PaperBroker]:
    clock = SetClock()
    journal = Journal(folder / "journal.db", clock)
    broker = PaperBroker(folder / "paper_broker.db", STARTING_CASH, clock=clock)

    for evening, trade_date, side, limit, prices in DAYS:
        clock.move_to(evening, 18, 0)
        run_id = journal.start_run(Mode.PAPER, evening, RunKind.EVENING)
        idea = TradeIdea("DEMO", RELIANCE, "RELIANCE", side, 8, paise(limit), "Chosen by hand for the demo")
        order = journal.create_order(journal.record_idea(run_id, idea), trade_date, OrderState.PROPOSED)
        journal.finish_run(run_id, "1 order ready")

        clock.move_to(trade_date, 9, 0)
        run_id = journal.start_run(Mode.PAPER, trade_date, RunKind.MORNING)
        journal.record_event(order.client_id, OrderState.SENDING)  # saved first, then sent
        broker_id = broker.submit(order)
        journal.record_event(order.client_id, OrderState.OPEN, broker_order_id=broker_id)
        journal.finish_run(run_id, "1 order sent")

        clock.move_to(trade_date, 16, 0)
        candle = Candle.for_day(trade_date, *prices)
        broker.run_session(trade_date, {RELIANCE: [candle]})
        follow(order, journal, broker)
        holdings = sum(p.quantity * candle.close_paise for p in broker.positions())
        journal.record_account_day(Mode.PAPER, AccountDay(trade_date, broker.cash_paise(), holdings))

    return journal, broker


def report(journal: Journal, broker: PaperBroker) -> None:
    for order in journal.orders_in(*OrderState):
        print(f"\n{order.client_id}: {order.side} {order.quantity} {order.symbol}, limit {rupees(order.limit_price_paise)}")
        for event in journal.history(order.client_id):
            print(f"  {event.at:%d %b %H:%M}  {event.state.replace('_', ' '):<11}{event.detail}")
        for fill in broker.find(order.client_id).fills:
            print(f"  Filled at {rupees(fill.price_paise)}, charges {rupees(fill.charges_paise)}")

    print("\nEnd of day        Cash        Holdings    Total")
    for day in journal.account_days(Mode.PAPER):
        amounts = (day.cash_paise, day.holdings_paise, day.total_paise)
        print(f"{day.market_date:%d %b %Y}  " + "".join(f"{rupees(a):>12}" for a in amounts))

    same = journal.positions(Mode.PAPER) == broker.positions()
    print(f"\nThe journal and the broker {'agree' if same else 'DISAGREE'} on what is held.")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        try:
            report(*run(Path(sys.argv[1])))
        except AlreadyRecorded as error:
            sys.exit(f"{error}. The journal refuses to repeat it. Use a new folder.")
    else:
        with tempfile.TemporaryDirectory() as temporary:
            report(*run(Path(temporary)))
