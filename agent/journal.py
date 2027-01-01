"""
journal.py — The agent's memory: what it wanted, checked, sent and got, and why.

One SQLite file, seven tables:

    runs ──< ideas ──< checks
               └──── orders ──< order_events
                        └─────< fills
    account_days

Each fact is stored once. An order's quantity lives on its idea, its state is its latest
event, and positions are added up from fills, so no two places can disagree.
"""
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from agent.db import append_only, open_db, transaction
from agent.models import (
    IST, Clock, Fill, Mode, Order, OrderState, Position, RunKind, Side, TradeIdea,
    make_client_id, now_ist, positions_from,
)

_APPLICATION_ID = 0x4A524E4C  # "JRNL"
_VERSION = 1

_SCHEMA = """
CREATE TABLE runs (
    id          INTEGER PRIMARY KEY,
    mode        TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    market_date TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('evening', 'morning')),
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    outcome     TEXT,
    UNIQUE (mode, market_date, kind)
) STRICT;

CREATE TABLE ideas (
    id                INTEGER PRIMARY KEY,
    run_id            INTEGER NOT NULL REFERENCES runs (id),
    strategy          TEXT NOT NULL,
    security_id       TEXT NOT NULL,
    symbol            TEXT NOT NULL,
    side              TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    quantity          INTEGER NOT NULL CHECK (quantity > 0),
    limit_price_paise INTEGER NOT NULL CHECK (limit_price_paise > 0),
    reason            TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    UNIQUE (run_id, security_id, side)
) STRICT;

CREATE TABLE checks (
    id           INTEGER PRIMARY KEY,
    idea_id      INTEGER NOT NULL REFERENCES ideas (id),
    rule         TEXT NOT NULL,
    allowed      INTEGER NOT NULL CHECK (allowed IN (0, 1)),
    limit_value  INTEGER,
    actual_value INTEGER,
    reason       TEXT NOT NULL,
    checked_at   TEXT NOT NULL
) STRICT;

CREATE TABLE orders (
    client_id  TEXT PRIMARY KEY CHECK (length(client_id) <= 30),
    idea_id    INTEGER NOT NULL UNIQUE REFERENCES ideas (id),
    trade_date TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE order_events (
    id              INTEGER PRIMARY KEY,
    client_id       TEXT NOT NULL REFERENCES orders (client_id),
    state           TEXT NOT NULL,
    detail          TEXT NOT NULL,
    broker_order_id TEXT,
    at              TEXT NOT NULL
) STRICT;

CREATE INDEX order_events_by_order ON order_events (client_id, id);

CREATE TABLE fills (
    id            INTEGER PRIMARY KEY,
    client_id     TEXT NOT NULL REFERENCES orders (client_id),
    trade_id      TEXT NOT NULL,
    quantity      INTEGER NOT NULL CHECK (quantity > 0),
    price_paise   INTEGER NOT NULL CHECK (price_paise > 0),
    charges_paise INTEGER NOT NULL CHECK (charges_paise >= 0),
    traded_at     TEXT NOT NULL,
    UNIQUE (client_id, trade_id)
) STRICT;

CREATE TABLE account_days (
    mode           TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    market_date    TEXT NOT NULL,
    cash_paise     INTEGER NOT NULL,
    holdings_paise INTEGER NOT NULL CHECK (holdings_paise >= 0),
    recorded_at    TEXT NOT NULL,
    PRIMARY KEY (mode, market_date)
) STRICT;

CREATE TRIGGER runs_finish_once BEFORE UPDATE ON runs WHEN OLD.finished_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'this run has already finished'); END;

CREATE TRIGGER runs_no_delete BEFORE DELETE ON runs
BEGIN SELECT RAISE(ABORT, 'runs cannot be deleted'); END;

""" + append_only("ideas", "checks", "orders", "order_events", "fills", "account_days")

_SELECT_ORDER = """
    SELECT o.client_id, r.mode, o.trade_date, i.security_id, i.symbol, i.side, i.quantity, i.limit_price_paise
    FROM orders o JOIN ideas i ON i.id = o.idea_id JOIN runs r ON r.id = i.run_id
"""


class JournalError(Exception):
    """The journal refused a record."""


class AlreadyRecorded(JournalError):
    """This run, idea, order or day is already in the journal. Doing it again is a mistake."""


@dataclass(frozen=True)
class OrderEvent:
    state: OrderState
    detail: str
    broker_order_id: str | None
    at: datetime


@dataclass(frozen=True)
class AccountDay:
    market_date: date
    cash_paise: int
    holdings_paise: int

    @property
    def total_paise(self) -> int:
        return self.cash_paise + self.holdings_paise


class Journal:
    def __init__(self, path: str | Path, clock: Clock = now_ist) -> None:
        self._db = open_db(path, _SCHEMA, _APPLICATION_ID, _VERSION)
        self._clock = clock

    def close(self) -> None:
        self._db.close()

    # ── Runs ─────────────────────────────────────────────────────────────

    def start_run(self, mode: Mode, market_date: date, kind: RunKind) -> int:
        """Raises AlreadyRecorded if this run has started before, even if it crashed halfway."""
        with self._write(f"The {mode} {kind} run for {market_date} has already started"):
            return self._insert(
                "runs", mode=mode, market_date=market_date.isoformat(), kind=kind, started_at=self._now()
            )

    def finish_run(self, run_id: int, outcome: str) -> None:
        with self._write():
            changed = self._db.execute(
                "UPDATE runs SET finished_at = ?, outcome = ? WHERE id = ?", (self._now(), outcome, run_id)
            ).rowcount
            if not changed:
                raise JournalError(f"There is no run {run_id}")

    # ── Ideas and checks ─────────────────────────────────────────────────

    def record_idea(self, run_id: int, idea: TradeIdea) -> int:
        with self._write(f"This run already has an idea to {idea.side} {idea.symbol}"):
            return self._insert(
                "ideas", run_id=run_id, strategy=idea.strategy, security_id=idea.security_id,
                symbol=idea.symbol, side=idea.side, quantity=idea.quantity,
                limit_price_paise=idea.limit_price_paise, reason=idea.reason, created_at=self._now(),
            )

    def record_check(
        self, idea_id: int, rule: str, allowed: bool, reason: str,
        limit_value: int | None = None, actual_value: int | None = None,
    ) -> None:
        with self._write():
            self._insert(
                "checks", idea_id=idea_id, rule=rule, allowed=int(allowed), reason=reason,
                limit_value=limit_value, actual_value=actual_value, checked_at=self._now(),
            )

    # ── Orders ───────────────────────────────────────────────────────────

    def create_order(self, idea_id: int, trade_date: date, state: OrderState, detail: str = "") -> Order:
        """
        Turn a recorded idea into an order, with its first event.

        The order is built from the stored idea, so it cannot differ from what was checked.
        """
        row = self._db.execute(
            "SELECT i.*, r.mode FROM ideas i JOIN runs r ON r.id = i.run_id WHERE i.id = ?", (idea_id,)
        ).fetchone()
        if row is None:
            raise JournalError(f"There is no idea {idea_id}")
        idea = TradeIdea(
            row["strategy"], row["security_id"], row["symbol"], Side(row["side"]),
            row["quantity"], row["limit_price_paise"], row["reason"],
        )
        client_id = make_client_id(Mode(row["mode"]), trade_date, idea)
        with self._write(f"Order {client_id} is already in the journal"):
            self._insert(
                "orders", client_id=client_id, idea_id=idea_id,
                trade_date=trade_date.isoformat(), created_at=self._now(),
            )
            self._insert_event(client_id, state, detail, None)
        return self.order(client_id)

    def record_event(
        self, client_id: str, state: OrderState, detail: str = "", broker_order_id: str | None = None
    ) -> None:
        with self._write():
            self._insert_event(client_id, state, detail, broker_order_id)

    def record_fill(self, client_id: str, fill: Fill) -> bool:
        """
        Save one trade. Returns False if it was already saved, so asking the broker
        about the same order twice cannot count its shares twice.
        """
        values = (fill.quantity, fill.price_paise, fill.charges_paise, _text(fill.traded_at))
        with self._write():
            order = self.order(client_id)
            rows = self._db.execute("SELECT * FROM fills WHERE client_id = ?", (client_id,)).fetchall()
            for row in rows:
                if row["trade_id"] == fill.trade_id:
                    saved = (row["quantity"], row["price_paise"], row["charges_paise"], row["traded_at"])
                    if saved != values:
                        raise JournalError(f"Trade {fill.trade_id} is saved with different details")
                    return False
            total = sum(row["quantity"] for row in rows) + fill.quantity
            if total > order.quantity:
                raise JournalError(f"{client_id}: {total} shares filled on an order for {order.quantity}")
            self._insert(
                "fills", client_id=client_id, trade_id=fill.trade_id, quantity=fill.quantity,
                price_paise=fill.price_paise, charges_paise=fill.charges_paise, traded_at=_text(fill.traded_at),
            )
            return True

    def order(self, client_id: str) -> Order:
        row = self._db.execute(f"{_SELECT_ORDER} WHERE o.client_id = ?", (client_id,)).fetchone()
        if row is None:
            raise JournalError(f"There is no order {client_id}")
        return _order(row)

    def orders_in(self, *states: OrderState) -> list[Order]:
        """Orders whose latest event is one of these states, oldest first."""
        marks = ", ".join("?" * len(states))
        rows = self._db.execute(
            f"""{_SELECT_ORDER}
            JOIN order_events e ON e.id = (SELECT max(id) FROM order_events WHERE client_id = o.client_id)
            WHERE e.state IN ({marks}) ORDER BY o.rowid""",
            states,
        )
        return [_order(row) for row in rows]

    def history(self, client_id: str) -> list[OrderEvent]:
        """Everything that happened to one order. The last entry is its state now."""
        rows = self._db.execute("SELECT * FROM order_events WHERE client_id = ? ORDER BY id", (client_id,))
        return [
            OrderEvent(OrderState(r["state"]), r["detail"], r["broker_order_id"], datetime.fromisoformat(r["at"]))
            for r in rows
        ]

    # ── Account ──────────────────────────────────────────────────────────

    def positions(self, mode: Mode) -> list[Position]:
        """What we should hold, by our own records. Compare it with the broker's answer."""
        rows = self._db.execute(
            """SELECT i.security_id, i.symbol, i.side, f.quantity, f.price_paise
            FROM fills f JOIN orders o USING (client_id) JOIN ideas i ON i.id = o.idea_id
            JOIN runs r ON r.id = i.run_id WHERE r.mode = ? ORDER BY f.traded_at, f.id""",
            (mode,),
        )
        return positions_from((r[0], r[1], Side(r[2]), r[3], r[4]) for r in rows)

    def record_account_day(self, mode: Mode, day: AccountDay) -> None:
        with self._write(f"The {mode} account for {day.market_date} is already recorded"):
            self._insert(
                "account_days", mode=mode, market_date=day.market_date.isoformat(), cash_paise=day.cash_paise,
                holdings_paise=day.holdings_paise, recorded_at=self._now(),
            )

    def account_days(self, mode: Mode) -> list[AccountDay]:
        """Oldest first. Losses are worked out from these, so they are not stored."""
        rows = self._db.execute("SELECT * FROM account_days WHERE mode = ? ORDER BY market_date", (mode,))
        return [AccountDay(date.fromisoformat(r["market_date"]), r["cash_paise"], r["holdings_paise"]) for r in rows]

    # ── Helpers ──────────────────────────────────────────────────────────

    @contextmanager
    def _write(self, if_repeated: str = "Already recorded") -> Iterator[None]:
        """One all-or-nothing write, with database refusals turned into plain messages."""
        try:
            with transaction(self._db):
                yield
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorname in ("SQLITE_CONSTRAINT_UNIQUE", "SQLITE_CONSTRAINT_PRIMARYKEY"):
                raise AlreadyRecorded(if_repeated) from error
            raise JournalError(str(error)) from error

    def _insert(self, table: str, **values) -> int:
        columns, marks = ", ".join(values), ", ".join("?" * len(values))
        return self._db.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values())
        ).lastrowid

    def _insert_event(self, client_id: str, state: OrderState, detail: str, broker_order_id: str | None) -> None:
        self._insert(
            "order_events", client_id=client_id, state=OrderState(state), detail=detail,
            broker_order_id=broker_order_id, at=self._now(),
        )

    def _now(self) -> str:
        return _text(self._clock())


def _text(moment: datetime) -> str:
    return moment.astimezone(IST).isoformat(timespec="seconds")


def _order(row: sqlite3.Row) -> Order:
    return Order(
        row["client_id"], Mode(row["mode"]), date.fromisoformat(row["trade_date"]), row["security_id"],
        row["symbol"], Side(row["side"]), row["quantity"], row["limit_price_paise"],
    )
