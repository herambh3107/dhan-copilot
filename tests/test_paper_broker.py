from datetime import timedelta

import pytest

from agent.broker import BrokerError, BrokerStatus
from agent.charges import delivery_charges
from agent.journal import Journal
from agent.models import Mode, Side, paise
from agent.paper_broker import PaperBroker
from tests.helpers import DAY, FakeClock, day_candle, five_minutes, order

NEXT_DAY = DAY + timedelta(days=1)
CASH = paise("50000")


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def broker(tmp_path, clock):
    broker = PaperBroker(tmp_path / "broker.db", CASH, clock=clock)
    yield broker
    broker.close()


def play(broker, clock, *candles, day=DAY, security_id="2885"):
    clock.set(day, 16)
    broker.run_session(day, {security_id: candles})


def hold_ten_shares(broker, clock):
    """Buy 10 at 100 on DAY, then move to the next morning."""
    broker.submit(order(limit="110"))
    play(broker, clock, day_candle("100", "101", "99", "100"))
    clock.set(NEXT_DAY, 9)


@pytest.mark.parametrize("side, limit, candle, price", [
    # Opens within the limit: the open, plus 0.05% against us
    (Side.BUY, "1010", ("1000", "1020", "990", "1000"), "1000.50"),
    (Side.SELL, "990", ("1000", "1020", "980", "1000"), "999.50"),
    # Slippage never goes past the limit
    (Side.BUY, "1000", ("1000", "1020", "990", "1000"), "1000"),
    (Side.SELL, "1000", ("1000", "1020", "980", "1000"), "1000"),
    # Goes past the limit later in the day: the limit itself
    (Side.BUY, "995", ("1000", "1020", "990", "1000"), "995"),
    (Side.SELL, "1015", ("1000", "1020", "980", "1000"), "1015"),
    # Only touches the limit, or never gets there: no fill
    (Side.BUY, "990", ("1000", "1020", "990", "1000"), None),
    (Side.SELL, "1020", ("1000", "1020", "980", "1000"), None),
    (Side.BUY, "900", ("1000", "1020", "990", "1000"), None),
])
def test_how_a_limit_order_fills(broker, clock, side, limit, candle, price):
    day = DAY
    if side is Side.SELL:
        hold_ten_shares(broker, clock)
        day = NEXT_DAY
    sent = order(side, 10, limit, day)
    broker.submit(sent)
    play(broker, clock, day_candle(*candle, day=day), day=day)
    seen = broker.find(sent.client_id)
    if price is None:
        assert (seen.status, seen.fills) == (BrokerStatus.EXPIRED, ())
        assert "never went past the limit" in seen.reason
    else:
        assert (seen.status, seen.fills[0].price_paise) == (BrokerStatus.FILLED, paise(price))


def test_cash_and_shares_after_a_round_trip(broker, clock):
    hold_ten_shares(broker, clock)
    bought = paise("1000.50")
    after_buying = CASH - bought - delivery_charges(Side.BUY, 10, paise("100.05"))
    assert broker.cash_paise() == after_buying
    assert [(p.quantity, p.average_price_paise) for p in broker.positions()] == [(10, paise("100.05"))]

    broker.submit(order(Side.SELL, 10, "110", NEXT_DAY))
    play(broker, clock, day_candle("105", "112", "104", "111", NEXT_DAY), day=NEXT_DAY)
    assert broker.cash_paise() == after_buying + paise("1100") - delivery_charges(Side.SELL, 10, paise("110"))
    assert broker.positions() == []


def test_a_late_order_cannot_use_the_days_open(broker, clock):
    """Sent at 10:02 when the day opened at 90. The 90 was already gone."""
    clock.set(DAY, 10, 2)
    sent = order(limit="100")
    broker.submit(sent)
    play(
        broker, clock,
        five_minutes(10, 5, "97", "98", "96", "97"),
        five_minutes(10, 0, "95", "99", "94", "97"),
        five_minutes(9, 15, "90", "96", "89", "95"),
    )
    [fill] = broker.find(sent.client_id).fills
    assert (fill.price_paise, fill.traded_at.strftime("%H:%M")) == (paise("97.05"), "10:05")


def test_a_late_order_with_only_a_daily_candle_expires_with_the_reason(broker, clock):
    clock.set(DAY, 10, 2)
    sent = order()
    broker.submit(sent)
    play(broker, clock, day_candle("90", "96", "89", "95"))
    seen = broker.find(sent.client_id)
    assert seen.status is BrokerStatus.EXPIRED and "after the order arrived at 10:02" in seen.reason


def test_a_missing_price_changes_nothing(broker, clock):
    first, second = order(), order(security_id="1333")
    broker.submit(first)
    broker.submit(second)
    good = day_candle("99", "101", "98", "100")
    with pytest.raises(BrokerError, match="no prices for STOCK1333"):
        play(broker, clock, good)
    with pytest.raises(BrokerError, match="no prices"):
        play(broker, clock, day_candle("99", "101", "98", "100", NEXT_DAY))
    assert broker.find(first.client_id).status is BrokerStatus.OPEN
    assert broker.cash_paise() == CASH

    broker.run_session(DAY, {"2885": [good], "1333": [good]})
    broker.run_session(DAY, {"2885": [good], "1333": [good]})  # a repeat does nothing
    assert [p.quantity for p in broker.positions()] == [10, 10]


def test_an_unfinished_day_cannot_be_played(broker, clock):
    broker.submit(order())
    clock.set(DAY, 15, 29)
    with pytest.raises(BrokerError, match="not finished"):
        broker.run_session(DAY, {"2885": [day_candle("99", "101", "98", "100")]})


def test_an_order_cannot_be_sent_twice(broker):
    broker.submit(order())
    with pytest.raises(BrokerError, match="already sent"):
        broker.submit(order())


def test_a_live_order_is_refused(broker):
    live = order(mode=Mode.LIVE)
    with pytest.raises(BrokerError, match="live order"):
        broker.submit(live)
    assert broker.find(live.client_id) is None


def test_cash_promised_to_open_orders_is_not_free(broker):
    first = order(quantity=300)                          # about 30,000 of the 50,000
    second = order(quantity=300, security_id="1333")
    first_id = broker.submit(first)
    broker.submit(second)
    seen = broker.find(second.client_id)
    assert seen.status is BrokerStatus.REJECTED and "Needs ₹30,0" in seen.reason

    broker.cancel(first_id)
    third = order(quantity=300, security_id="1594")
    broker.submit(third)
    assert broker.find(third.client_id).status is BrokerStatus.OPEN


def test_charges_count_towards_the_cash_needed(broker):
    everything = order(quantity=500)
    broker.submit(everything)
    assert broker.find(everything.client_id).status is BrokerStatus.REJECTED


def test_shares_can_only_be_sold_once(broker, clock):
    hold_ten_shares(broker, clock)
    first = order(Side.SELL, 6, day=NEXT_DAY)
    second = order(Side.SELL, 5, day=NEXT_DAY, strategy="OTHER")
    broker.submit(first)
    broker.submit(second)
    assert broker.find(first.client_id).status is BrokerStatus.OPEN
    assert broker.find(second.client_id).reason == "Sells 5 shares but only 4 are free"


def test_an_order_after_the_close_is_rejected(broker, clock):
    clock.set(DAY, 15, 30)
    broker.submit(order())
    assert "already closed" in broker.find(order().client_id).reason


def test_only_an_open_order_can_be_cancelled(broker, clock):
    broker_id = broker.submit(order())
    broker.cancel(broker_id)
    assert broker.find(order().client_id).status is BrokerStatus.CANCELLED
    for bad in (broker_id, "PAPER-99", "nonsense"):
        with pytest.raises(BrokerError):
            broker.cancel(bad)
    clock.set(DAY, 16)
    broker.run_session(DAY, {})  # nothing is open, so no prices are needed


def test_the_account_survives_a_restart(broker, clock, tmp_path):
    hold_ten_shares(broker, clock)
    again = PaperBroker(tmp_path / "broker.db", CASH, clock=clock)
    assert (again.cash_paise(), again.positions()) == (broker.cash_paise(), broker.positions())
    with pytest.raises(BrokerError, match="opened with ₹50,000.00"):
        PaperBroker(tmp_path / "broker.db", paise("100000"))


def test_the_brokers_file_cannot_be_opened_as_the_journal(broker, tmp_path):
    with pytest.raises(ValueError, match="different kind of file"):
        Journal(tmp_path / "broker.db")
