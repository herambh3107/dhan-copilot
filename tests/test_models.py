from datetime import datetime

import pytest

from agent.models import Fill, Mode, Side, make_client_id, paise, positions_from, rupees
from tests.helpers import DAY, day_candle, idea


def test_money_is_exact_and_refuses_floats():
    assert paise("1228.80") == 122880
    assert paise("0.1") + paise("0.2") == paise("0.3")
    with pytest.raises(TypeError):
        paise(1228.80)


@pytest.mark.parametrize("amount, text", [
    (0, "₹0.00"), (5, "₹0.05"), (99900, "₹999.00"), (100000, "₹1,000.00"),
    (13424900, "₹1,34,249.00"), (1234567890, "₹1,23,45,678.90"), (-36050, "-₹360.50"),
])
def test_rupees_uses_indian_grouping(amount, text):
    assert rupees(amount) == text


def test_client_id_is_the_same_every_time_and_differs_by_mode():
    assert make_client_id(Mode.LIVE, DAY, idea()) == "20270118-MOM-2885-B"
    assert make_client_id(Mode.PAPER, DAY, idea(Side.SELL)) == "P-20270118-MOM-2885-S"


def test_longest_client_id_fits_dhans_30_characters():
    longest = make_client_id(Mode.PAPER, DAY, idea(strategy="ABCDEF", security_id="12345678"))
    assert len(longest) == 28


@pytest.mark.parametrize("bad", [
    {"quantity": 0}, {"quantity": 1.5}, {"limit": "0"}, {"security_id": "RELIANCE"}, {"strategy": "momentum"},
])
def test_impossible_ideas_are_refused(bad):
    with pytest.raises(ValueError):
        idea(**bad)


def test_times_without_a_timezone_are_refused():
    with pytest.raises(ValueError):
        Fill("T1", 1, 100, 0, datetime(2027, 1, 18, 9, 15))


def test_impossible_candle_is_refused():
    with pytest.raises(ValueError):
        day_candle("100", "99", "95", "98")


def test_selling_some_shares_keeps_the_average_cost():
    buys = [("1", "A", Side.BUY, 10, 10000), ("1", "A", Side.BUY, 10, 20000)]
    [held] = positions_from([*buys, ("1", "A", Side.SELL, 5, 50000)])
    assert (held.quantity, held.average_price_paise) == (15, 15000)
    assert positions_from([*buys, ("1", "A", Side.SELL, 20, 50000)]) == []
    with pytest.raises(ValueError):
        positions_from([*buys, ("1", "A", Side.SELL, 21, 50000)])
