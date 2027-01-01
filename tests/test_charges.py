from agent.charges import delivery_charges
from agent.models import Side, paise


def test_buying_10000_rupees():
    # STT 10 + stamp duty 1.50 rounded to 2 + exchange 0.31 + SEBI 0.01 + GST 0.06
    assert delivery_charges(Side.BUY, 10, paise("1000")) == paise("12.38")


def test_selling_10000_rupees():
    # STT 10 + demat 12.50 + exchange 0.31 + SEBI 0.01 + GST 2.31
    assert delivery_charges(Side.SELL, 10, paise("1000")) == paise("25.13")


def test_round_trip_matches_the_launch_plan():
    both = delivery_charges(Side.BUY, 10, paise("1000")) + delivery_charges(Side.SELL, 10, paise("1000"))
    assert abs(both - paise("37")) < paise("1")
