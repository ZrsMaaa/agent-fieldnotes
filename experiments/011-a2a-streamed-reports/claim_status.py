"""Read one expense claim from an existing SQLite ledger."""

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def lookup_claim(db_path: str | Path, claim_id: str) -> dict:
    """Return the committed receipts and exact total for the supplied claim ID."""
    if not isinstance(claim_id, str) or not claim_id.strip():
        raise ValueError("A nonempty claim ID is required.")

    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute(
            "SELECT receipt_id, cents FROM booked_receipts "
            "WHERE claim_id = ? ORDER BY receipt_id",
            (claim_id,),
        )
        receipts = [
            {"receipt_id": receipt_id, "cents": int(cents)}
            for receipt_id, cents in rows
        ]

    if not receipts:
        return {"status": "not_found", "claim_id": claim_id}
    return {
        "status": "booked",
        "claim_id": claim_id,
        "total_cents": sum(receipt["cents"] for receipt in receipts),
        "receipts": receipts,
    }


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("Usage: python claim_status.py LEDGER CLAIM_ID")
    try:
        result = lookup_claim(sys.argv[1], sys.argv[2])
    except (OSError, ValueError, sqlite3.Error) as error:
        sys.exit(f"Could not look up claim: {error}")
    print(json.dumps(result))
