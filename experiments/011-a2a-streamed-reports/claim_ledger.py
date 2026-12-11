"""Post locally reviewed expense claims to one SQLite ledger."""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from a2a.types import a2a_pb2 as pb

from report_review import Receipt, review_task


@contextmanager
def _ledger(db_path: Path):
    with closing(sqlite3.connect(db_path, isolation_level=None)) as db, db:
        # A reviewed integer can exceed SQLite's signed 64-bit range.
        db.execute("""
            CREATE TABLE IF NOT EXISTS booked_receipts (
                receipt_id TEXT PRIMARY KEY NOT NULL,
                claim_id TEXT NOT NULL,
                cents TEXT NOT NULL
            )
        """)
        yield db


def book_claim(
    db_path: Path, claim_id: str, task: pb.Task, *, expected_task_id: str,
    limit_cents: int, source_receipts: tuple[Receipt, ...],
) -> str:
    """Post a reviewed receipt set once under the submitter's stable claim ID."""
    if not isinstance(claim_id, str) or not claim_id.strip():
        raise ValueError("A nonempty claim ID is required.")
    if type(limit_cents) is not int or limit_cents < 0:
        raise ValueError("The limit must be a nonnegative integer in cents.")
    if source_receipts is None:
        raise ValueError("Booking requires independently identified source receipts.")
    source_receipts = tuple(source_receipts)
    review = review_task(
        task, expected_task_id=expected_task_id, limit_cents=limit_cents,
        source_receipts=source_receipts,
    )
    if review.decision != "within_limit":
        raise ValueError(
            review.reason or f"Total {review.total_cents} cents exceeds the limit of {limit_cents}."
        )

    receipts = {receipt.receipt_id: receipt.cents for receipt in source_receipts}
    with _ledger(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT receipt_id, cents FROM booked_receipts WHERE claim_id = ?", (claim_id,))
        previous = {receipt_id: int(cents) for receipt_id, cents in rows}
        if previous:
            if previous != receipts:
                raise ValueError(f"Claim {claim_id!r} was booked with different receipts or amounts.")
            return "already_booked"

        for receipt_id, cents in receipts.items():
            inserted = db.execute(
                "INSERT INTO booked_receipts (receipt_id, claim_id, cents) VALUES (?, ?, ?) "
                "ON CONFLICT(receipt_id) DO NOTHING",
                (receipt_id, claim_id, str(cents)),
            )
            if not inserted.rowcount:
                raise ValueError(f"Receipt {receipt_id!r} is already booked under another claim.")
    return "booked"


def ledger_totals(db_path: Path) -> tuple[int, int]:
    """Return the persisted claim count and exact total in integer cents."""
    with _ledger(db_path) as db:
        claims = set()
        total = 0
        for claim_id, cents in db.execute("SELECT claim_id, cents FROM booked_receipts"):
            claims.add(claim_id)
            total += int(cents)
        return len(claims), total
