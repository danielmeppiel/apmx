"""A team's mail: one SQLite file for each receiver, shared by many programs.

Other tools read and write the same table (docs/member.md), so its columns are an interface.
Standard library only: a hook starts this for each tool call that finds new mail.
"""

import os
import sqlite3
import stat
import time
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

KINDS = ("status", "done", "bug", "ruling_req", "record_req", "security", "plan_change")
QUESTION = "ruling_req"
# APMX itself leaves idem_key and closed_at empty. Other programs that share the table need them.
TABLE = """
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, from_unit TEXT NOT NULL, to_unit TEXT NOT NULL,
  kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '-', body TEXT NOT NULL DEFAULT '',
  default_action TEXT, expires_at REAL, state TEXT NOT NULL DEFAULT 'new',
  idem_key TEXT UNIQUE, claimed_at REAL, closed_at REAL)
"""
READ = (
    "rowid",
    "ts",
    "from_unit",
    "to_unit",
    "kind",
    "ref",
    "body",
    "default_action",
    "expires_at",
)
NEEDED = {*READ[1:], "state", "claimed_at"}


class MailError(Exception):
    """This file cannot be used as an inbox."""


def connect(path: str | Path, *, seconds: float = 10) -> sqlite3.Connection:
    """Open an inbox, and create it if it is missing. Never change another kind of file."""
    path = Path(path)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise MailError(f"{path} is not a regular file.") from None
    db = sqlite3.connect(path, timeout=seconds, isolation_level=None)
    db.text_factory = lambda raw: raw.decode("utf-8", "replace")
    try:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and not NEEDED <= {row[1] for row in db.execute("PRAGMA table_info(messages)")}:
            raise MailError(f"{path} is a database of something else, not an inbox.")
        _write_ahead(db, seconds)
        db.execute(TABLE)
    except BaseException as exc:
        db.close()
        if isinstance(exc, sqlite3.Error):
            raise MailError(f"{path} cannot be used as an inbox ({exc}).") from exc
        raise
    return db


def _write_ahead(db: sqlite3.Connection, seconds: float) -> None:
    """Several programs may open a new inbox together; SQLite does not wait for this switch."""
    end = time.monotonic() + seconds
    while db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
        try:
            db.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.05)
    db.execute("PRAGMA synchronous=NORMAL")


@contextmanager
def transaction(db: sqlite3.Connection) -> Iterator[None]:
    """All or nothing, and no other program writes in between."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    finally:
        if db.in_transaction:
            db.execute("ROLLBACK")


def plain(text: object, *, joint: str = "\n  ") -> str:
    """Text for a reader that prints line by line: no line of it can pass for another message."""
    lines = (
        "".join(sign for sign in line if sign == "\t" or unicodedata.category(sign)[0] != "C")
        for line in str(text).splitlines()
    )
    return joint.join(lines).strip()


def send(
    db: sqlite3.Connection,
    sender: str,
    receiver: str,
    kind: str,
    text: str,
    *,
    ref: str = "-",
    default: str | None = None,
    expires_at: float | None = None,
) -> int:
    default = None if default is None else plain(default, joint=" ")
    ref = plain(ref, joint=" ") or "-"
    return db.execute(
        "INSERT INTO messages(ts,from_unit,to_unit,kind,ref,body,default_action,expires_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (time.time(), sender, receiver, kind, ref, plain(text), default, expires_at),
    ).lastrowid


def clock(moment: object) -> str:
    try:
        return datetime.fromtimestamp(float(moment), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return "unknown"


def _text(value: object, longest: int | None = None) -> str:
    text = value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value or "")
    return text if longest is None else text[:longest]


def _message(row: tuple) -> dict:
    number, moment, sender, receiver, kind, ref, body, default, end = row
    message = {
        "id": number,
        "time": clock(moment),
        "from": _text(sender, 64),
        "to": _text(receiver, 64),
        "kind": _text(kind, 64),
        "ref": _text(ref, 200),
        "text": _text(body),
    }
    if end is not None:
        message.update(answer_by=clock(end), default=_text(default, 500))
    return message


def waiting(db: sqlite3.Connection, name: str) -> Iterator[dict]:
    """New mail to this name, oldest first."""
    query = f"SELECT {','.join(READ)} FROM messages WHERE state='new' AND to_unit=? ORDER BY rowid"
    return map(_message, db.execute(query, (name,)))


def claim(db: sqlite3.Connection, name: str, last: int) -> None:
    """Mark new mail up to this number as handed over. A row's state never moves back."""
    db.execute(
        "UPDATE messages SET state='claimed', claimed_at=?"
        " WHERE state='new' AND to_unit=? AND rowid<=?",
        (time.time(), name, last),
    )


def past(db: sqlite3.Connection, side: str, name: str) -> Iterator[tuple[float, dict]]:
    """Mail to or from this name in any state, with its time: one row in memory at a time."""
    column = {"to": "to_unit", "from": "from_unit"}[side]
    query = f"SELECT {','.join(READ)} FROM messages WHERE {column}=? ORDER BY rowid"
    for row in db.execute(query, (name,)):
        yield (row[1] if isinstance(row[1], int | float) else 0.0), _message(row)
