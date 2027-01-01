import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest

from agent.journal import AccountDay, AlreadyRecorded, Journal, JournalError
from agent.models import Fill, Mode, OrderState, RunKind, Side, paise
from tests.helpers import DAY, FakeClock, idea


@pytest.fixture
def journal(tmp_path):
    journal = Journal(tmp_path / "journal.db", FakeClock())
    yield journal
    journal.close()


def make_order(journal, kind=RunKind.EVENING, mode=Mode.PAPER, **rest):
    run_id = journal.start_run(mode, DAY, kind)
    return journal.create_order(journal.record_idea(run_id, idea(**rest)), DAY, OrderState.PROPOSED)


def fill(trade_id="T1", quantity=10, price="100"):
    return Fill(trade_id, quantity, paise(price), 1238, FakeClock()())


def test_a_run_cannot_start_twice_even_after_a_restart(journal, tmp_path):
    journal.start_run(Mode.PAPER, DAY, RunKind.EVENING)
    with pytest.raises(AlreadyRecorded, match="already started"):
        journal.start_run(Mode.PAPER, DAY, RunKind.EVENING)
    with pytest.raises(AlreadyRecorded):
        Journal(tmp_path / "journal.db").start_run(Mode.PAPER, DAY, RunKind.EVENING)
    journal.start_run(Mode.PAPER, DAY, RunKind.MORNING)
    journal.start_run(Mode.LIVE, DAY, RunKind.EVENING)


def test_only_one_of_eight_simultaneous_starts_wins(tmp_path):
    def start(_):
        journal = Journal(tmp_path / "journal.db")
        try:
            journal.start_run(Mode.PAPER, DAY, RunKind.EVENING)
            return True
        except AlreadyRecorded:
            return False
        finally:
            journal.close()

    with ThreadPoolExecutor(8) as pool:
        assert sorted(pool.map(start, range(8))) == [False] * 7 + [True]


def test_a_finished_run_cannot_be_rewritten(journal):
    run_id = journal.start_run(Mode.PAPER, DAY, RunKind.EVENING)
    journal.finish_run(run_id, "no trades wanted")
    with pytest.raises(JournalError, match="already finished"):
        journal.finish_run(run_id, "something else")
    with pytest.raises(JournalError, match="no run 99"):
        journal.finish_run(99, "ok")


def test_one_idea_per_run_stock_and_side(journal):
    run_id = journal.start_run(Mode.PAPER, DAY, RunKind.EVENING)
    journal.record_idea(run_id, idea())
    journal.record_idea(run_id, idea(Side.SELL))
    with pytest.raises(AlreadyRecorded):
        journal.record_idea(run_id, idea(quantity=99))


def test_an_order_is_built_from_the_idea_and_cannot_repeat(journal):
    run_id = journal.start_run(Mode.PAPER, DAY, RunKind.EVENING)
    idea_id = journal.record_idea(run_id, idea(quantity=7, limit="123.45"))
    order = journal.create_order(idea_id, DAY, OrderState.PROPOSED)
    assert (order.client_id, order.quantity, order.limit_price_paise) == ("P-20270118-MOM-2885-B", 7, 12345)
    with pytest.raises(AlreadyRecorded):
        journal.create_order(idea_id, DAY, OrderState.PROPOSED)
    with pytest.raises(AlreadyRecorded):
        journal.create_order(idea_id, DAY + timedelta(days=1), OrderState.PROPOSED)
    assert len(journal.history(order.client_id)) == 1


def test_the_state_is_the_latest_event(journal):
    order = make_order(journal)
    journal.record_event(order.client_id, OrderState.SENDING)
    journal.record_event(order.client_id, OrderState.OPEN, broker_order_id="PAPER-1")
    assert [e.state for e in journal.history(order.client_id)] == ["proposed", "sending", "open"]
    assert journal.orders_in(OrderState.OPEN, OrderState.UNKNOWN) == [order]
    assert journal.orders_in(OrderState.PROPOSED, OrderState.SENDING) == []


def test_the_same_trade_counts_once(journal):
    order = make_order(journal)
    assert journal.record_fill(order.client_id, fill(quantity=4)) is True
    assert journal.record_fill(order.client_id, fill(quantity=4)) is False
    assert journal.positions(Mode.PAPER)[0].quantity == 4
    with pytest.raises(JournalError, match="different details"):
        journal.record_fill(order.client_id, fill(quantity=5))


def test_an_order_cannot_fill_more_than_it_asked_for(journal):
    order = make_order(journal)
    journal.record_fill(order.client_id, fill("T1", 6))
    with pytest.raises(JournalError, match="11 shares filled on an order for 10"):
        journal.record_fill(order.client_id, fill("T2", 5))
    journal.record_fill(order.client_id, fill("T2", 4))
    assert journal.positions(Mode.PAPER)[0].quantity == 10


def test_paper_shares_never_count_as_live(journal):
    order = make_order(journal)
    journal.record_fill(order.client_id, fill())
    assert journal.positions(Mode.LIVE) == []


def test_records_cannot_be_edited_or_deleted(journal, tmp_path):
    order = make_order(journal)
    journal.record_check(1, "largest order", True, "within the limit", paise("10000"), paise("1000"))
    journal.record_fill(order.client_id, fill())
    journal.record_account_day(Mode.PAPER, AccountDay(DAY, 1, 2))
    outside = sqlite3.connect(tmp_path / "journal.db")
    for table in ("ideas", "checks", "orders", "order_events", "fills", "account_days"):
        for change in (f"UPDATE {table} SET rowid = rowid", f"DELETE FROM {table}"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                outside.execute(change)
    with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
        outside.execute("DELETE FROM runs")


def test_account_days(journal):
    journal.record_account_day(Mode.PAPER, AccountDay(DAY, paise("40000"), paise("9843.20")))
    [day] = journal.account_days(Mode.PAPER)
    assert day.total_paise == paise("49843.20")
    with pytest.raises(AlreadyRecorded):
        journal.record_account_day(Mode.PAPER, AccountDay(DAY, 0, 0))


def test_unknown_orders_are_refused(journal):
    with pytest.raises(JournalError):
        journal.record_event("nope", OrderState.OPEN)
    with pytest.raises(JournalError):
        journal.record_fill("nope", fill())
    with pytest.raises(JournalError):
        journal.create_order(99, DAY, OrderState.PROPOSED)


@pytest.mark.skipif(os.name == "nt", reason="uses a Unix signal")
def test_an_order_survives_the_app_being_killed_before_it_is_sent(tmp_path):
    """The crash that matters most: recorded, then killed before the broker hears of it."""
    script = textwrap.dedent("""
        import os, signal, sys
        from agent.journal import Journal
        from agent.models import Mode, OrderState, RunKind
        from tests.helpers import DAY, idea
        journal = Journal(sys.argv[1])
        run_id = journal.start_run(Mode.PAPER, DAY, RunKind.MORNING)
        order = journal.create_order(journal.record_idea(run_id, idea()), DAY, OrderState.PROPOSED)
        journal.record_event(order.client_id, OrderState.SENDING)
        journal._db.execute("BEGIN IMMEDIATE")  # and one write is cut off halfway
        journal._insert_event(order.client_id, OrderState.OPEN, "", "never saved")
        os.kill(os.getpid(), signal.SIGKILL)
    """)
    root = Path(__file__).parents[1]
    path = tmp_path / "journal.db"
    killed = subprocess.run([sys.executable, "-c", script, path], cwd=root, capture_output=True, text=True)
    assert killed.returncode == -signal.SIGKILL, killed.stderr

    journal = Journal(path)
    [order] = journal.orders_in(OrderState.SENDING)
    assert [e.state for e in journal.history(order.client_id)] == ["proposed", "sending"]
