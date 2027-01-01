"""
models.py — The words every part of the agent shares.

Two rules keep these safe to pass around:
  - Money is a whole number of paise, never a float. In floats 0.1 + 0.2 is not 0.3.
  - Objects are frozen. An order cannot change between being recorded and being sent.
"""
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum

IST = timezone(timedelta(hours=5, minutes=30))
MARKET_OPEN = time(9, 15, tzinfo=IST)
MARKET_CLOSE = time(15, 30, tzinfo=IST)

Clock = Callable[[], datetime]


def now_ist() -> datetime:
    return datetime.now(IST)


def paise(rupees: str | int | Decimal) -> int:
    """paise("1228.80") -> 122880. Takes text, not a float, so nothing is lost on the way in."""
    if isinstance(rupees, float):
        raise TypeError('Pass rupees as text, such as paise("1228.80"), not as a float')
    return int((Decimal(rupees) * 100).quantize(Decimal(1), ROUND_HALF_UP))


def rupees(amount_paise: int) -> str:
    """rupees(13424900) -> '₹1,34,249.00', with Indian digit grouping."""
    whole, part = divmod(abs(amount_paise), 100)
    digits = str(whole)
    head, tail = digits[:-3], digits[-3:]
    head = re.sub(r"(?<=\d)(?=(\d\d)+$)", ",", head)
    sign = "-" if amount_paise < 0 else ""
    return f"{sign}₹{head + ',' if head else ''}{tail}.{part:02d}"


class Mode(StrEnum):
    PAPER = "paper"
    LIVE = "live"


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class RunKind(StrEnum):
    EVENING = "evening"
    MORNING = "morning"


class OrderState(StrEnum):
    """
    The names from the design's "life of an order".

    Only the names live here. Which state may follow which is the order manager's
    job, so the journal records a state without judging it.
    """
    PROPOSED = "proposed"
    BLOCKED = "blocked"
    AWAITING_YOU = "awaiting_you"
    DROPPED = "dropped"
    SENDING = "sending"
    UNKNOWN = "unknown"
    PAUSED = "paused"
    OPEN = "open"
    PART_FILLED = "part_filled"
    FILLED = "filled"
    NOT_FILLED = "not_filled"


@dataclass(frozen=True)
class TradeIdea:
    """A trade the rule wants. Nothing has been checked or approved yet."""
    strategy: str  # short code used in the order's ID, such as "MOM"
    security_id: str
    symbol: str
    side: Side
    quantity: int
    limit_price_paise: int
    reason: str = ""

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Z0-9]{1,6}", self.strategy):
            raise ValueError(f"strategy must be 1 to 6 capital letters or digits: {self.strategy!r}")
        if not re.fullmatch(r"[0-9]{1,8}", self.security_id):
            raise ValueError(f"security_id must be Dhan's numeric ID: {self.security_id!r}")
        _require_positive_int("quantity", self.quantity)
        _require_positive_int("limit_price_paise", self.limit_price_paise)


@dataclass(frozen=True)
class Order:
    """An idea that has an ID and a day to trade on."""
    client_id: str
    mode: Mode
    trade_date: date
    security_id: str
    symbol: str
    side: Side
    quantity: int
    limit_price_paise: int


def make_client_id(mode: Mode, trade_date: date, idea: TradeIdea) -> str:
    """
    The same trade always gets the same ID, so a repeat is refused instead of sent twice.
    Example: 20270118-MOM-2885-B, or P-20270118-MOM-2885-B on paper.

    Dhan allows 30 characters from a-z A-Z 0-9 - _ . and the longest ID here has 28.
    """
    side = "B" if idea.side is Side.BUY else "S"
    prefix = "P-" if mode is Mode.PAPER else ""
    return f"{prefix}{trade_date:%Y%m%d}-{idea.strategy}-{idea.security_id}-{side}"


@dataclass(frozen=True)
class Fill:
    """One trade at the exchange. A large order can have several."""
    trade_id: str
    quantity: int
    price_paise: int
    charges_paise: int
    traded_at: datetime

    def __post_init__(self) -> None:
        _require_positive_int("quantity", self.quantity)
        _require_positive_int("price_paise", self.price_paise)
        require_timezone(self.traded_at)


@dataclass(frozen=True)
class Position:
    """Shares held now. cost_paise is what those shares cost, before charges."""
    security_id: str
    symbol: str
    quantity: int
    cost_paise: int

    @property
    def average_price_paise(self) -> int:
        return _divide(self.cost_paise, self.quantity)


def positions_from(trades: Iterable[tuple[str, str, Side, int, int]]) -> list[Position]:
    """
    Add up (security_id, symbol, side, quantity, price_paise) trades, oldest first.
    A sale removes shares at their average cost, so the average of the rest stays the same.
    """
    held: dict[str, Position] = {}
    for security_id, symbol, side, quantity, price in trades:
        old = held.get(security_id, Position(security_id, symbol, 0, 0))
        if side is Side.BUY:
            new = Position(security_id, symbol, old.quantity + quantity, old.cost_paise + quantity * price)
        elif quantity > old.quantity:
            raise ValueError(f"{symbol}: sold {quantity} shares but only {old.quantity} were held")
        else:
            left = old.quantity - quantity
            new = Position(security_id, symbol, left, _divide(old.cost_paise * left, old.quantity))
        held[security_id] = new
    return [p for p in held.values() if p.quantity]


@dataclass(frozen=True)
class Candle:
    """Prices between two moments. Works for a day or for 5 minutes."""
    start: datetime
    end: datetime
    open_paise: int
    high_paise: int
    low_paise: int
    close_paise: int

    def __post_init__(self) -> None:
        require_timezone(self.start)
        require_timezone(self.end)
        if self.end <= self.start:
            raise ValueError("A candle must end after it starts")
        for name in ("open_paise", "high_paise", "low_paise", "close_paise"):
            _require_positive_int(name, getattr(self, name))
        if not (
            self.low_paise <= min(self.open_paise, self.close_paise)
            and max(self.open_paise, self.close_paise) <= self.high_paise
        ):
            raise ValueError(f"Open and close must lie between low and high: {self}")

    @classmethod
    def for_day(cls, day: date, open_: str, high: str, low: str, close: str) -> "Candle":
        """One candle for a whole session, 09:15 to 15:30."""
        return cls(
            datetime.combine(day, MARKET_OPEN), datetime.combine(day, MARKET_CLOSE),
            paise(open_), paise(high), paise(low), paise(close),
        )


def _divide(total: int, parts: int) -> int:
    """Divide to the nearest whole number without going through a float."""
    return (2 * total + parts) // (2 * parts)


def require_timezone(moment: datetime) -> None:
    if moment.tzinfo is None:
        raise ValueError("Times need a timezone, such as datetime.now(IST)")


def _require_positive_int(name: str, value: int) -> None:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a whole number above zero: {value!r}")
