"""Ask a read-only A2A agent about a lost booking reply before resubmitting."""

import asyncio
import hashlib
import json
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from booking_crash import CLAIM_ID, submit_until_exit
from booking_retry import booking_service, send_booking_bytes
from receipt_service import receipt_service, reconcile_claim
from report_review import SOURCE_RECEIPTS, Receipt, receipt_amounts, serve_expenses


async def run_remote_recovery(
    directory: Path, boundary: str, expected_receipts: tuple[Receipt, ...]
) -> dict:
    """Recover a synthetic booking using the manifest held by the inquiring agent."""
    ledger = directory / "claims.sqlite"
    async with AsyncExitStack() as original:
        reporter = await serve_expenses(original, SOURCE_RECEIPTS)
        submitted_receipt_amounts = receipt_amounts(SOURCE_RECEIPTS)
        payload, observed_exit = await submit_until_exit(reporter, ledger, boundary)

    # Start the read-only service after the original booking and reporting services stop.
    async with receipt_service(ledger) as reader:
        first_lookup = await reconcile_claim(reader, CLAIM_ID, expected_receipts)
        retry_attempts = []
        outcome = first_lookup
        if first_lookup["status"] == "not_found":
            if receipt_amounts(expected_receipts) != submitted_receipt_amounts:
                outcome = {"claim_id": CLAIM_ID, "status": "conflict"}
            else:
                async with AsyncExitStack() as replacement:
                    reporter = await serve_expenses(replacement, SOURCE_RECEIPTS)
                    address, retry_attempts = await replacement.enter_async_context(
                        booking_service(reporter, ledger)
                    )
                    await send_booking_bytes(address, payload)
                outcome = await reconcile_claim(reader, CLAIM_ID, expected_receipts)
    return {
        "exit": observed_exit,
        "submitted_sha256": hashlib.sha256(payload).hexdigest(),
        "first_lookup": first_lookup,
        "retry_attempts": retry_attempts,
        "outcome": outcome,
    }


async def main() -> None:
    # Keep both the count and the total unchanged while replacing one meal receipt.
    rail, meal, _, parking = SOURCE_RECEIPTS
    another_manifest = (rail, meal, Receipt("meal-20", 2000), parking)
    cases = (
        ("before_commit", "before_commit", SOURCE_RECEIPTS),
        ("after_commit", "after_commit", SOURCE_RECEIPTS),
        ("same_total_other_receipt", "after_commit", another_manifest),
    )
    with TemporaryDirectory() as tmp:
        results = {}
        for name, boundary, manifest in cases:
            directory = Path(tmp) / name
            directory.mkdir()
            results[name] = await run_remote_recovery(directory, boundary, manifest)
        print(json.dumps(results, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
