"""Durable amount and period review receipts for each draft."""

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
from typing import Literal


def _decision(amount: list[bool], period: list[bool]) -> str:
    if len(amount) > 1 or len(period) > 1:
        return "conflict"
    if not amount or not period:
        return "pending"
    return "publish" if amount[0] and period[0] else "revise"


class ReviewReceipts:
    def __init__(self, path: str | Path, *, create: bool = True):
        self._uri = Path(path).resolve().as_uri()
        if create:
            with self._connect("rwc") as db:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS review_receipts (
                        task_id BLOB NOT NULL,
                        revision TEXT NOT NULL,
                        role TEXT NOT NULL CHECK (role IN ('amount', 'period')),
                        passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
                        PRIMARY KEY (task_id, revision, role, passed)
                    ) WITHOUT ROWID
                """)

    @contextmanager
    def _connect(self, mode):
        uri = f"{self._uri}?mode={mode}"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=30)) as db:
            if mode != "ro":
                db.execute("PRAGMA synchronous = FULL")
            yield db

    def record(self, task_id: str, revision: int, role: Literal["amount", "period"], passed: bool) -> None:
        if not isinstance(task_id, str) or not isinstance(revision, int):
            raise ValueError("task_id must be a string and revision must be an integer")
        if role not in ("amount", "period"):
            raise ValueError("role must be amount or period")
        if type(passed) is not bool:
            raise ValueError("passed must be a boolean")

        # Task IDs can contain unpaired surrogates. Revisions can exceed SQLite's signed 64-bit range.
        task_bytes = task_id.encode("utf-8", "surrogatepass")
        with self._connect("rw") as db:
            db.execute("""
                INSERT INTO review_receipts (task_id, revision, role, passed)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (task_id, revision, role, passed) DO NOTHING
            """, (task_bytes, hex(revision), role, passed))

    def status(self) -> list[dict]:
        drafts = {}
        with self._connect("ro") as db:
            for task_bytes, revision, role, passed in db.execute("""
                SELECT task_id, revision, role, passed FROM review_receipts
                ORDER BY task_id, revision, role, passed
            """):
                address = (task_bytes.decode("utf-8", "surrogatepass"), int(revision, 16))
                votes = drafts.setdefault(address, {"amount": [], "period": []})
                votes[role].append(bool(passed))

        return [
            {"task_id": task_id, "revision": revision, **votes,
             "status": _decision(votes["amount"], votes["period"])}
            for (task_id, revision), votes in sorted(drafts.items())
        ]
