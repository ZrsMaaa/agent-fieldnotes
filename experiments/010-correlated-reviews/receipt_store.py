"""Durable amount and period review receipts for each draft."""

from contextlib import closing, contextmanager
from pathlib import Path
import re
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
                # Old writers and readers must never mistake a bound vote for a legacy vote.
                db.execute("""
                    CREATE TABLE IF NOT EXISTS bound_review_receipts (
                        task_id BLOB NOT NULL,
                        revision TEXT NOT NULL,
                        digest TEXT NOT NULL CHECK (length(digest) = 64 AND digest NOT GLOB '*[^0-9a-f]*'),
                        role TEXT NOT NULL CHECK (role IN ('amount', 'period')),
                        passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
                        PRIMARY KEY (task_id, revision, digest, role, passed)
                    ) WITHOUT ROWID
                """)

    @contextmanager
    def _connect(self, mode):
        uri = f"{self._uri}?mode={mode}"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=30)) as db:
            if mode != "ro":
                db.execute("PRAGMA synchronous = FULL")
            yield db

    def record(
        self, task_id: str, revision: int, role: Literal["amount", "period"], passed: bool,
        *, digest: str | None = None,
    ) -> None:
        if not isinstance(task_id, str) or not isinstance(revision, int):
            raise ValueError("task_id must be a string and revision must be an integer")
        if role not in ("amount", "period"):
            raise ValueError("role must be amount or period")
        if type(passed) is not bool:
            raise ValueError("passed must be a boolean")
        if digest is not None and (
            not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
        ):
            raise ValueError("digest must be a lowercase SHA-256 hex string")

        # Task IDs can contain unpaired surrogates. Revisions can exceed SQLite's signed 64-bit range.
        task_bytes = task_id.encode("utf-8", "surrogatepass")
        with self._connect("rw") as db:
            if digest is None:
                db.execute("""
                    INSERT INTO review_receipts (task_id, revision, role, passed)
                    VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING
                """, (task_bytes, hex(revision), role, passed))
            else:
                db.execute("""
                    INSERT INTO bound_review_receipts (task_id, revision, digest, role, passed)
                    VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
                """, (task_bytes, hex(revision), digest, role, passed))

    def status(self) -> list[dict]:
        drafts = {}
        with self._connect("ro") as db:
            # A read-only client may open a legacy database before its first new writer.
            db.execute("BEGIN")
            query = "SELECT task_id, revision, '' AS digest, role, passed FROM review_receipts"
            if db.execute("""
                SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'bound_review_receipts'
            """).fetchone():
                query += """
                    UNION ALL SELECT task_id, revision, digest, role, passed FROM bound_review_receipts
                """
            for task_bytes, revision, digest, role, passed in db.execute(query):
                address = (task_bytes.decode("utf-8", "surrogatepass"), int(revision, 16), digest)
                votes = drafts.setdefault(address, {"amount": [], "period": []})
                votes[role].append(bool(passed))

        rows = []
        for (task_id, revision, digest), votes in sorted(drafts.items()):
            row = {"task_id": task_id, "revision": revision}
            if digest:
                row["digest"] = digest
            row["amount"] = sorted(votes["amount"])
            row["period"] = sorted(votes["period"])
            row["status"] = _decision(row["amount"], row["period"])
            rows.append(row)
        return rows
