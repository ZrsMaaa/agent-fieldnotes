"""Exercise report booking across abrupt process exits around the SQLite commit."""

import argparse
import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import grpc
from a2a.types import a2a_pb2 as pb

import booking_retry
import claim_ledger
from claim_status import lookup_claim
from report_review import RPC_TIMEOUT, SOURCE_RECEIPTS, serve_expenses

CLAIM_ID = "crash-expense-55"
CRASH_CODE = 73
BOUNDARIES = ("before_commit", "after_commit")
CHILD_TIMEOUT = 20


def _exit_at_boundary(boundary: str, **evidence: object) -> None:
    print(json.dumps({"boundary": boundary, **evidence}), flush=True)
    os._exit(CRASH_CODE)


async def _worker(reporter: str, ledger: Path, boundary: str) -> None:
    # Patch only the child process. The regular BookingService and SQLite transaction
    # still perform review, write all four receipts, and handle the same request.
    original_ledger = claim_ledger._ledger
    original_book = booking_retry.book_claim
    request_hashes = []

    @contextmanager
    def exit_before_commit(path: Path):
        with original_ledger(path) as db:
            yield db
            if not db.in_transaction:
                raise RuntimeError("No active transaction at the pre-commit boundary.")
            _exit_at_boundary("before_commit", pending_rows=db.total_changes, request_hashes=request_hashes)

    def exit_after_commit(*args, **kwargs):
        outcome = original_book(*args, **kwargs)
        _exit_at_boundary("after_commit", booking=outcome, request_hashes=request_hashes)

    async with AsyncExitStack() as resources:
        if boundary == "before_commit":
            resources.enter_context(patch.object(claim_ledger, "_ledger", exit_before_commit))
        elif boundary == "after_commit":
            resources.enter_context(patch.object(booking_retry, "book_claim", exit_after_commit))
        address, _ = await resources.enter_async_context(
            booking_retry.booking_service(reporter, ledger, request_hashes=request_hashes)
        )
        print(address, flush=True)
        await asyncio.to_thread(sys.stdin.buffer.read)


@asynccontextmanager
async def _start_worker(reporter: str, ledger: Path, boundary: str):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-u", str(Path(__file__).resolve()),
        "--worker", reporter, str(ledger.resolve()), boundary,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        ready = await asyncio.wait_for(process.stdout.readline(), timeout=CHILD_TIMEOUT)
        if not ready:
            raise RuntimeError("The booking process exited before announcing its address.")
        yield ready.decode("ascii").strip(), process
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), timeout=CHILD_TIMEOUT)
        except TimeoutError:
            process.kill()
            await process.wait()


@asynccontextmanager
async def crashing_booking(reporter: str, ledger: Path, boundary: str):
    """Start a fresh booking worker and collect its exit evidence after the call."""
    if boundary not in BOUNDARIES:
        raise ValueError(f"Unknown transaction boundary: {boundary!r}")
    if ledger.exists():
        raise FileExistsError(ledger)
    claim_ledger.ledger_totals(ledger)
    evidence = {}
    async with _start_worker(reporter, ledger, boundary) as (address, crashed):
        yield address, evidence
        exit_code = await asyncio.wait_for(crashed.wait(), timeout=RPC_TIMEOUT)
        marker = await asyncio.wait_for(crashed.stdout.readline(), timeout=RPC_TIMEOUT)
        if exit_code != CRASH_CODE or not marker:
            raise RuntimeError(f"Expected an injected exit, got {exit_code}.")
        evidence.update(json.loads(marker), code=exit_code)
        if evidence["boundary"] != boundary:
            raise RuntimeError(f"The worker exited at {evidence['boundary']!r}.")


async def submit_until_exit(reporter: str, ledger: Path, boundary: str) -> tuple[bytes, dict]:
    """Send one booking request and observe the process exit before the client gets a reply."""
    payload = pb.SendMessageRequest(
        message=pb.Message(
            role=pb.Role.ROLE_USER,
            message_id="submit-crash-55",
            metadata={"claim_id": CLAIM_ID},
            parts=[pb.Part(text="Send the expense report.")],
        )
    ).SerializeToString(deterministic=True)

    async with crashing_booking(reporter, ledger, boundary) as (address, evidence):
        try:
            await booking_retry.send_booking_bytes(address, payload)
        except grpc.aio.AioRpcError as error:
            if error.code() != grpc.StatusCode.UNAVAILABLE:
                raise
            first_status = error.code().name
        else:
            raise RuntimeError("The crashed server returned a booking reply.")
    return payload, {"client_status": first_status, **evidence}


async def run_crash_trial(directory: Path, boundary: str) -> dict:
    """Crash one booking process at the chosen boundary and resend in a fresh process."""
    ledger = directory / "claims.sqlite"
    async with AsyncExitStack() as resources:
        reporter = await serve_expenses(resources, SOURCE_RECEIPTS)
        payload, observed_exit = await submit_until_exit(reporter, ledger, boundary)
        before_retry = lookup_claim(ledger, CLAIM_ID)
        async with _start_worker(reporter, ledger, "none") as (address, restarted):
            retry = await booking_retry.send_booking_bytes(address, payload)
        if restarted.returncode != 0:
            raise RuntimeError(f"The restarted worker exited with code {restarted.returncode}.")

    count, total = claim_ledger.ledger_totals(ledger)
    return {
        "exit": observed_exit,
        "before_retry": before_retry,
        "retry": retry,
        "after_retry": lookup_claim(ledger, CLAIM_ID),
        "ledger": {"count": count, "total_cents": total},
    }


async def _run_trials(directory: Path) -> dict:
    results = {}
    for boundary in BOUNDARIES:
        case_directory = directory / boundary
        case_directory.mkdir()
        results[boundary] = await run_crash_trial(case_directory, boundary)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", nargs=3, metavar=("REPORTER", "LEDGER", "BOUNDARY"),
                        help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.worker:
        reporter, ledger, boundary = options.worker
        asyncio.run(_worker(reporter, Path(ledger), boundary))
    else:
        with TemporaryDirectory() as scratch:
            print(json.dumps(asyncio.run(_run_trials(Path(scratch))), indent=2))
