from agent.demo import report, run
from agent.models import Mode, paise


def test_the_demo_ends_with_matching_records(tmp_path, capsys):
    journal, broker = run(tmp_path)
    assert journal.positions(Mode.PAPER) == broker.positions() == []
    # 50,000 - 9,828.96 - 11.37 + 9,760.64 - 25.12, worked out by hand
    assert journal.account_days(Mode.PAPER)[-1].total_paise == paise("49895.19")
    report(journal, broker)
    assert "agree on what is held" in capsys.readouterr().out
