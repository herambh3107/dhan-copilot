"""
db.py — Opens a SQLite file the same safe way for the journal and the paper broker.
"""
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def open_db(path: str | Path, schema: str, application_id: int, version: int) -> sqlite3.Connection:
    """
    Open the file, creating its tables on first use.

    application_id marks which kind of file this is, so the broker's file can never be
    opened as the journal by mistake.
    """
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None, timeout=10)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        # A commit returns only once the row is on the disk. An order is recorded before it
        # is sent, and that promise is worthless if a power cut can undo the record.
        db.execute("PRAGMA synchronous = FULL")
        db.execute("PRAGMA fullfsync = ON")  # macOS needs this too; elsewhere it does nothing

        with transaction(db):
            found = tuple(db.execute(f"PRAGMA {p}").fetchone()[0] for p in ("application_id", "user_version"))
            empty = db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0
            if empty and found == (0, 0):
                for statement in schema.split(";\n\n"):
                    db.execute(statement)
                db.execute(f"PRAGMA application_id = {application_id}")
                db.execute(f"PRAGMA user_version = {version}")
            elif found != (application_id, version):
                raise ValueError(f"{path} is a different kind of file, or from another version of the agent")
    except BaseException:
        db.close()
        raise
    return db


@contextmanager
def transaction(db: sqlite3.Connection) -> Iterator[None]:
    """Everything inside is saved together, or none of it is."""
    db.execute("BEGIN IMMEDIATE")  # take the write lock now, so what we read cannot change under us
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def append_only(*tables: str) -> str:
    """Triggers that make the database itself refuse to edit or delete a row."""
    return ";\n\n".join(
        f"CREATE TRIGGER {table}_no_{action.lower()} BEFORE {action} ON {table} "
        f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
        for table in tables
        for action in ("UPDATE", "DELETE")
    )
