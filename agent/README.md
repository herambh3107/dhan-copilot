# The trading agent

Built so far: the part that remembers (journal) and the part that pretends to be Dhan (paper broker).
Nothing here can place a real order.

| File | What it does |
|---|---|
| `models.py` | Shared words: idea, order, fill, position, candle. Money is whole paise |
| `charges.py` | What a delivery trade costs at Dhan |
| `journal.py` | Records every run, idea, check, order, event and fill in one SQLite file |
| `broker.py` | The five things the agent needs from any broker |
| `paper_broker.py` | Fills orders against real prices with pretend money |
| `demo.py` | Three paper orders on real RELIANCE prices |

## Try it

You need Python 3.11 or newer. The agent uses only the standard library.

```bash
python -m agent.demo             # no login or internet needed
python -m agent.demo my-records  # keeps the two database files

pip install -r requirements-dev.txt
python -m pytest
```

To look inside the journal: `sqlite3 my-records/journal.db "SELECT * FROM order_events"`

## Not built yet

The risk gate, the order manager and its rules for moving between order states, the Dhan
version of the broker, the scheduler and alerts. The dashboard does not use the agent yet.
