"""
paper_broker.py — A pretend Dhan. Orders fill against real prices with pretend money.

It keeps its own file and never reads the journal, just as Dhan never does. That makes
comparing the two at the end of a day a real test instead of a comparison with itself.

How an order fills:
  - Only prices from after the order arrived count, so it can never use a price it had
    already seen.
  - At the open, if the open is within the limit. Slippage makes the price slightly worse,
    but never worse than the limit.
  - Later in the day, at the limit, if the price goes past it. Just touching the limit is
    not enough, because other orders may be ahead in the queue.
  - Otherwise it expires at the close.

Simpler than real life: orders fill completely or not at all, and splits, bonus shares and
dividends are ignored.
"""
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from pathlib import Path

from agent.broker import BrokerError, BrokerOrder, BrokerStatus
from agent.charges import delivery_charges
from agent.db import append_only, open_db, transaction
from agent.models import (
    IST, MARKET_CLOSE, Candle, Clock, Fill, Mode, Order, Position, Side, now_ist, positions_from, rupees,
)

_APPLICATION_ID = 0x50425254  # "PBRT"
_VERSION = 1

_SCHEMA = """
CREATE TABLE account (
    id                  INTEGER PRIMARY KEY CHECK (id = 1),
    starting_cash_paise INTEGER NOT NULL CHECK (starting_cash_paise > 0)
) STRICT;

CREATE TABLE orders (
    id                INTEGER PRIMARY KEY,
    client_id         TEXT NOT NULL UNIQUE,
    trade_date        TEXT NOT NULL,
    security_id       TEXT NOT NULL,
    symbol            TEXT NOT NULL,
    side              TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    quantity          INTEGER NOT NULL CHECK (quantity > 0),
    limit_price_paise INTEGER NOT NULL CHECK (limit_price_paise > 0),
    status            TEXT NOT NULL,
    reason            TEXT NOT NULL,
    submitted_at      TEXT NOT NULL
) STRICT;

CREATE TABLE trades (
    id            INTEGER PRIMARY KEY,
    order_id      INTEGER NOT NULL UNIQUE REFERENCES orders (id),
    price_paise   INTEGER NOT NULL CHECK (price_paise > 0),
    charges_paise INTEGER NOT NULL CHECK (charges_paise >= 0),
    traded_at     TEXT NOT NULL
) STRICT;

""" + append_only("account", "trades")


class PaperBroker:
    """Follows the Broker contract. run_session() is the extra part that plays the exchange."""

    def __init__(
        self, path: str | Path, starting_cash_paise: int, slippage_bps: int = 5, clock: Clock = now_ist
    ) -> None:
        self._db = open_db(path, _SCHEMA, _APPLICATION_ID, _VERSION)
        self._clock = clock
        self._slippage_bps = slippage_bps  # 5 is 0.05%, the figure used in the strategy tests
        with transaction(self._db):
            self._db.execute("INSERT OR IGNORE INTO account VALUES (1, ?)", (starting_cash_paise,))
        opened_with = self._starting_cash()
        if opened_with != starting_cash_paise:
            self.close()
            raise BrokerError(
                f"This paper account was opened with {rupees(opened_with)}, not {rupees(starting_cash_paise)}. "
                "Use a new file to start again."
            )

    def close(self) -> None:
        self._db.close()

    # ── The Broker contract ──────────────────────────────────────────────

    def submit(self, order: Order) -> str:
        """
        A bad order comes back REJECTED, as at Dhan. A repeated ID raises an error, which is
        stricter than Dhan on purpose: sending an order twice is a bug we want to hear about.
        """
        if order.mode is not Mode.PAPER:
            raise BrokerError(f"{order.client_id} is a live order and cannot go to the paper broker")
        now = self._clock()
        with transaction(self._db):
            if self.find(order.client_id):
                raise BrokerError(f"{order.client_id} was already sent")
            reason = self._why_rejected(order, now)
            row_id = self._db.execute(
                """INSERT INTO orders (client_id, trade_date, security_id, symbol, side, quantity,
                limit_price_paise, status, reason, submitted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    order.client_id, order.trade_date.isoformat(), order.security_id, order.symbol, order.side,
                    order.quantity, order.limit_price_paise,
                    BrokerStatus.REJECTED if reason else BrokerStatus.OPEN, reason, now.astimezone(IST).isoformat(),
                ),
            ).lastrowid
        return f"PAPER-{row_id}"

    def find(self, client_id: str) -> BrokerOrder | None:
        row = self._db.execute(
            """SELECT o.*, t.id AS trade_id, t.price_paise, t.charges_paise, t.traded_at
            FROM orders o LEFT JOIN trades t ON t.order_id = o.id WHERE o.client_id = ?""",
            (client_id,),
        ).fetchone()
        if row is None:
            return None
        fills = ()
        if row["trade_id"]:
            fills = (Fill(
                f"PAPER-T{row['trade_id']}", row["quantity"], row["price_paise"], row["charges_paise"],
                datetime.fromisoformat(row["traded_at"]),
            ),)
        return BrokerOrder(f"PAPER-{row['id']}", client_id, BrokerStatus(row["status"]), fills, row["reason"])

    def cancel(self, broker_order_id: str) -> None:
        with transaction(self._db):
            changed = self._db.execute(
                "UPDATE orders SET status = ? WHERE 'PAPER-' || id = ? AND status = ?",
                (BrokerStatus.CANCELLED, broker_order_id, BrokerStatus.OPEN),
            ).rowcount
            if not changed:
                raise BrokerError(f"{broker_order_id} is not open, so it cannot be cancelled")

    def positions(self) -> list[Position]:
        return positions_from(
            (r["security_id"], r["symbol"], Side(r["side"]), r["quantity"], r["price_paise"]) for r in self._trades()
        )

    def cash_paise(self) -> int:
        cash = self._starting_cash()
        for r in self._trades():
            value = r["quantity"] * r["price_paise"]
            cash += (value if r["side"] == Side.SELL else -value) - r["charges_paise"]
        return cash

    # ── The pretend exchange ─────────────────────────────────────────────

    def run_session(self, trade_date: date, candles: Mapping[str, Sequence[Candle]]) -> None:
        """
        Play one finished trading day against its open orders. candles maps a security ID to
        that day's prices: one daily candle, or 5-minute candles for orders sent after 09:15.

        If any price is missing, nothing changes and it can be run again.
        """
        if self._clock() < datetime.combine(trade_date, MARKET_CLOSE):
            raise BrokerError(f"The session of {trade_date} has not finished yet")
        with transaction(self._db):
            for row in self._open_orders(trade_date):
                day = [
                    c for c in candles.get(row["security_id"], ())
                    if c.start.astimezone(IST).date() == trade_date
                ]
                if not day:
                    raise BrokerError(f"There are no prices for {row['symbol']} on {trade_date}")
                self._settle(row, sorted(day, key=lambda c: c.start))

    def _settle(self, row: sqlite3.Row, day: list[Candle]) -> None:
        arrived = datetime.fromisoformat(row["submitted_at"])
        usable = [c for c in day if c.start >= arrived]
        side, limit = Side(row["side"]), row["limit_price_paise"]
        for candle in usable:
            filled = _fill(side, limit, candle, self._slippage_bps)
            if filled:
                price, at = filled
                self._db.execute(
                    "INSERT INTO trades (order_id, price_paise, charges_paise, traded_at) VALUES (?, ?, ?, ?)",
                    (
                        row["id"], price, delivery_charges(side, row["quantity"], price),
                        at.astimezone(IST).isoformat(),
                    ),
                )
                self._set_status(row["id"], BrokerStatus.FILLED, "")
                return
        reason = (
            f"The price never went past the limit of {rupees(limit)}" if usable
            else f"There are no prices from after the order arrived at {arrived:%H:%M}. Use 5-minute candles."
        )
        self._set_status(row["id"], BrokerStatus.EXPIRED, reason)

    # ── Helpers ──────────────────────────────────────────────────────────

    def _why_rejected(self, order: Order, now: datetime) -> str:
        """Empty if the order is fine. Cash and shares promised to open orders are not free."""
        if now >= datetime.combine(order.trade_date, MARKET_CLOSE):
            return f"The market has already closed on {order.trade_date}"
        open_orders = self._open_orders()
        if order.side is Side.BUY:
            free = self.cash_paise() - sum(
                _most_it_can_cost(r["quantity"], r["limit_price_paise"]) for r in open_orders if r["side"] == Side.BUY
            )
            needed = _most_it_can_cost(order.quantity, order.limit_price_paise)
            return f"Needs {rupees(needed)} but only {rupees(free)} is free" if needed > free else ""
        held = sum(p.quantity for p in self.positions() if p.security_id == order.security_id)
        promised = sum(
            r["quantity"] for r in open_orders if r["side"] == Side.SELL and r["security_id"] == order.security_id
        )
        free = held - promised
        return f"Sells {order.quantity} shares but only {free} are free" if order.quantity > free else ""

    def _open_orders(self, trade_date: date | None = None) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT * FROM orders WHERE status = :open AND (:day IS NULL OR trade_date = :day) ORDER BY id",
            {"open": BrokerStatus.OPEN, "day": trade_date and trade_date.isoformat()},
        ).fetchall()

    def _trades(self) -> list[sqlite3.Row]:
        return self._db.execute(
            """SELECT o.security_id, o.symbol, o.side, o.quantity, t.price_paise, t.charges_paise
            FROM trades t JOIN orders o ON o.id = t.order_id ORDER BY t.traded_at, t.id"""
        ).fetchall()

    def _set_status(self, row_id: int, status: BrokerStatus, reason: str) -> None:
        self._db.execute("UPDATE orders SET status = ?, reason = ? WHERE id = ?", (status, reason, row_id))

    def _starting_cash(self) -> int:
        return self._db.execute("SELECT starting_cash_paise FROM account").fetchone()[0]


def _fill(side: Side, limit: int, candle: Candle, slippage_bps: int) -> tuple[int, datetime] | None:
    """The price and time this candle fills the order at, or None."""
    slippage = -(-candle.open_paise * slippage_bps // 10_000)  # rounded up, against us
    if side is Side.BUY:
        if candle.open_paise <= limit:
            return min(limit, candle.open_paise + slippage), candle.start
        if candle.low_paise < limit:
            return limit, candle.end
    else:
        if candle.open_paise >= limit:
            return max(limit, candle.open_paise - slippage), candle.start
        if candle.high_paise > limit:
            return limit, candle.end
    return None


def _most_it_can_cost(quantity: int, limit_price_paise: int) -> int:
    return quantity * limit_price_paise + delivery_charges(Side.BUY, quantity, limit_price_paise)
