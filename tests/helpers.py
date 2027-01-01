from datetime import date, datetime, time

from agent.models import IST, Candle, Mode, Order, Side, TradeIdea, make_client_id, paise

DAY = date(2027, 1, 18)


class FakeClock:
    def __init__(self, day=DAY, hour=9, minute=0):
        self.set(day, hour, minute)

    def __call__(self):
        return self.now

    def set(self, day, hour, minute=0):
        self.now = datetime.combine(day, time(hour, minute), IST)


def idea(side=Side.BUY, quantity=10, limit="100", security_id="2885", strategy="MOM"):
    return TradeIdea(strategy, security_id, f"STOCK{security_id}", side, quantity, paise(limit), "test")


def order(side=Side.BUY, quantity=10, limit="100", day=DAY, mode=Mode.PAPER, **rest):
    i = idea(side, quantity, limit, **rest)
    return Order(
        make_client_id(mode, day, i), mode, day, i.security_id, i.symbol, side, quantity, i.limit_price_paise
    )


def day_candle(open_, high, low, close, day=DAY):
    return Candle.for_day(day, open_, high, low, close)


def five_minutes(hour, minute, open_, high, low, close, day=DAY):
    start = datetime.combine(day, time(hour, minute), IST)
    end = datetime.combine(day, time(hour, minute + 5), IST)
    return Candle(start, end, paise(open_), paise(high), paise(low), paise(close))
