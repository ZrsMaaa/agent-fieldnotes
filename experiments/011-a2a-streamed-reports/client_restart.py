"""Restart the A2A submitter after losing a booking reply, including a second loss."""

import argparse
import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import grpc

from booking_crash import crashing_booking
from booking_retry import booking_service, send_booking_bytes
from claim_ledger import ledger_totals
from receipt_service import receipt_service, reconcile_claim
from report_review import RPC_TIMEOUT, SOURCE_RECEIPTS, Receipt, receipt_amounts, serve_expenses
from submission_record import load_submission, prepare_submission


CLIENT_EXIT = 74


async def recover_submission(
    record: Path, reader: str, booking: str, current_receipts: tuple[Receipt, ...]
) -> dict:
    """Reconcile from local evidence and two RPC addresses, without ledger access."""
    saved = load_submission(record)
    first = await reconcile_claim(reader, saved.claim_id, saved.receipts)
    outcome = first
    if receipt_amounts(current_receipts) != receipt_amounts(saved.receipts):
        outcome = {"claim_id": saved.claim_id, "status": "conflict"}
    elif first["status"] == "not_found":
        try:
            await send_booking_bytes(booking, saved.payload)
        except grpc.aio.AioRpcError as error:
            if error.code() != grpc.StatusCode.UNAVAILABLE:
                raise
            outcome = {"claim_id": saved.claim_id, "status": "unknown"}
        else:
            outcome = await reconcile_claim(reader, saved.claim_id, saved.receipts)
            if outcome["status"] == "not_found":
                # The write succeeded, but the reader cannot confirm it yet.
                outcome = {"claim_id": saved.claim_id, "status": "unknown"}
    return {"lookup": first["status"], "outcome": outcome}


async def _client(record: Path, booking: str, reader: str | None, manifest: Path) -> None:
    receipts = tuple(Receipt(*pair) for pair in json.loads(manifest.read_bytes()))
    if reader is None:
        saved = prepare_submission(record, receipts)
        try:
            await send_booking_bytes(booking, saved.payload)
        except grpc.aio.AioRpcError as error:
            if error.code() != grpc.StatusCode.UNAVAILABLE:
                raise
            os._exit(CLIENT_EXIT)
        raise RuntimeError("Expected the original booking reply to be lost.")

    result = await recover_submission(record, reader, booking, receipts)
    print(json.dumps(result), flush=True)
    if result["outcome"]["status"] == "unknown":
        os._exit(CLIENT_EXIT)


async def _run_client(
    record: Path, booking: str, manifest: Path, reader: str | None = None
) -> tuple[int, dict | None]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).resolve()),
        "--client",
        str(record),
        booking,
        str(manifest),
        *([reader] if reader else []),
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5 * RPC_TIMEOUT)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode not in (0, CLIENT_EXIT):
        raise RuntimeError(f"Submitter failed with exit code {proc.returncode}.")
    return proc.returncode, json.loads(stdout) if reader else None


async def run_client_trial(
    directory: Path,
    boundary: str,
    *,
    current_receipts: tuple[Receipt, ...] = SOURCE_RECEIPTS,
    lose_retry_reply: bool = False,
) -> dict:
    """Only the harness sees both the client files and the booking ledger."""
    directory = directory.resolve()
    record = directory / "submission.sqlite"
    manifest = directory / "receipts.json"
    ledger = directory / "claims.sqlite"
    current = directory / "current-receipts.json"
    for path in (record, manifest, ledger, current):
        if path.exists():
            raise FileExistsError(path)
    current_amounts = receipt_amounts(current_receipts)
    with manifest.open("x", encoding="utf-8") as file:
        json.dump(list(receipt_amounts(SOURCE_RECEIPTS).items()), file)
    async with AsyncExitStack() as original:
        reporter = await serve_expenses(original, SOURCE_RECEIPTS)
        async with crashing_booking(reporter, ledger, boundary) as (address, evidence):
            submit_exit, _ = await _run_client(record, address, manifest)
    if submit_exit != CLIENT_EXIT:
        raise RuntimeError("The submitter did not exit at the lost reply.")

    with current.open("x", encoding="utf-8") as file:
        json.dump(list(current_amounts.items()), file)
    recoveries = []
    async with AsyncExitStack() as services:
        reader = await services.enter_async_context(receipt_service(ledger))
        reporter = await serve_expenses(services, SOURCE_RECEIPTS)
        incoming = []
        booking, _ = await services.enter_async_context(
            booking_service(
                reporter, ledger, lose_next_reply=lose_retry_reply, request_hashes=incoming
            )
        )
        for _ in range(2):
            start = len(incoming)
            code, result = await _run_client(record, booking, current, reader)
            recoveries.append({**result, "exit": code, "request_hashes": incoming[start:]})
            if code == 0:
                break

    count, total = ledger_totals(ledger)
    return {
        "booking_exit": evidence,
        "submit_exit": submit_exit,
        "recoveries": recoveries,
        "ledger": {"count": count, "total_cents": total},
    }


async def main() -> None:
    rail, meal, _, parking = SOURCE_RECEIPTS
    changed = (rail, meal, Receipt("meal-20", 2000), parking)
    cases = (
        ("before_commit", "before_commit", SOURCE_RECEIPTS, False),
        ("after_commit", "after_commit", SOURCE_RECEIPTS, False),
        ("lost_twice", "before_commit", SOURCE_RECEIPTS, True),
        ("replaced_receipt", "before_commit", changed, False),
    )
    with TemporaryDirectory() as tmp:
        results = {}
        for name, boundary, receipts, lose_again in cases:
            directory = Path(tmp) / name
            directory.mkdir()
            results[name] = await run_client_trial(
                directory, boundary, current_receipts=receipts, lose_retry_reply=lose_again
            )
        print(json.dumps(results, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", nargs="+", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.client:
        record, booking, manifest, *reader = options.client
        asyncio.run(_client(Path(record), booking, reader[0] if reader else None, Path(manifest)))
    else:
        asyncio.run(main())
