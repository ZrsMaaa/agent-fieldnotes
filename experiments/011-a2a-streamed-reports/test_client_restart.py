import asyncio
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import AsyncExitStack, closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import grpc
from a2a.types import a2a_pb2 as pb

from booking_retry import BookingService, booking_service, send_booking_bytes
from claim_ledger import ledger_totals
from claim_status import lookup_claim
from client_restart import _run_client, recover_submission, run_client_trial
from receipt_service import receipt_service
from report_review import SOURCE_RECEIPTS, Receipt, serve_expenses
from submission_record import _checksum, load_submission, prepare_submission


class ClientRestartTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    async def test_original_request_is_readable_when_the_server_receives_it(self):
        record = self.directory / "submission.sqlite"
        manifest = self.directory / "receipts.json"
        manifest.write_text(json.dumps([[r.receipt_id, r.cents] for r in SOURCE_RECEIPTS]))
        received = []

        async def inspect_submission(service, payload, context):
            saved = load_submission(record)
            received.append((saved.receipts, saved.payload == payload))
            await context.abort(grpc.StatusCode.UNAVAILABLE, "Drop the reply.")

        async with AsyncExitStack() as services:
            reporter = await serve_expenses(services, SOURCE_RECEIPTS)
            with patch.object(BookingService, "SendMessage", inspect_submission):
                async with booking_service(reporter, self.directory / "claims.sqlite") as (
                    booking,
                    _,
                ):
                    code, _ = await _run_client(record, booking, manifest)
        self.assertEqual(code, 74)
        self.assertEqual(received, [(SOURCE_RECEIPTS, True)])

    async def test_replay_preserves_noncanonical_protobuf_field_order(self):
        record = self.directory / "submission.sqlite"
        saved = prepare_submission(record, SOURCE_RECEIPTS)
        request = pb.SendMessageRequest.FromString(saved.payload)
        # Both encodings parse identically. Reserializing would change the wire bytes.
        metadata = pb.SendMessageRequest(metadata=request.metadata).SerializeToString()
        message = pb.SendMessageRequest(message=request.message).SerializeToString()
        reordered = (
            metadata + message if saved.payload == message + metadata else message + metadata
        )
        self.assertNotEqual(reordered, saved.payload)
        self.assertEqual(pb.SendMessageRequest.FromString(reordered), request)
        with closing(sqlite3.connect(record)) as db, db:
            (manifest,) = db.execute("SELECT manifest FROM submission").fetchone()
            db.execute(
                "UPDATE submission SET payload=?, checksum=?",
                (reordered, _checksum(reordered, manifest)),
            )

        ledger = self.directory / "claims.sqlite"
        self.assertEqual(ledger_totals(ledger), (0, 0))
        received = []
        async with AsyncExitStack() as services:
            reporter = await serve_expenses(services, SOURCE_RECEIPTS)
            booking, _ = await services.enter_async_context(
                booking_service(reporter, ledger, request_hashes=received)
            )
            reader = await services.enter_async_context(receipt_service(ledger))
            result = await recover_submission(record, reader, booking, SOURCE_RECEIPTS)
        self.assertEqual(result["outcome"]["status"], "confirmed")
        self.assertEqual(received, [hashlib.sha256(reordered).hexdigest()])

    async def test_restart_after_both_sides_exit(self):
        for boundary, lose_again, expected_lookups, sends in (
            ("before_commit", False, ["not_found"], [1]),
            ("after_commit", False, ["confirmed"], [0]),
            ("before_commit", True, ["not_found", "confirmed"], [1, 0]),
        ):
            with self.subTest(boundary=boundary, lose_again=lose_again):
                directory = self.directory / f"{boundary}-{lose_again}"
                directory.mkdir()
                result = await run_client_trial(
                    directory,
                    boundary,
                    current_receipts=tuple(reversed(SOURCE_RECEIPTS)),
                    lose_retry_reply=lose_again,
                )
                original = load_submission(directory / "submission.sqlite")
                digest = hashlib.sha256(original.payload).hexdigest()
                self.assertEqual(result["booking_exit"]["boundary"], boundary)
                self.assertEqual(result["booking_exit"]["request_hashes"], [digest])
                self.assertEqual(result["submit_exit"], 74)
                recoveries = result["recoveries"]
                self.assertEqual([r["lookup"] for r in recoveries], expected_lookups)
                self.assertEqual(
                    [r["request_hashes"] for r in recoveries], [[digest] * count for count in sends]
                )
                self.assertEqual([r["exit"] for r in recoveries], [74, 0] if lose_again else [0])
                if lose_again:
                    self.assertEqual(
                        recoveries[0]["outcome"],
                        {
                            "claim_id": original.claim_id,
                            "status": "unknown",
                        },
                    )
                ledger = directory / "claims.sqlite"
                self.assertEqual(ledger_totals(ledger), (1, 5500))
                booked = lookup_claim(ledger, original.claim_id)
                self.assertEqual(booked["status"], "booked")
                self.assertEqual(recoveries[-1]["outcome"], {**booked, "status": "confirmed"})
                self.assertEqual(
                    {r["receipt_id"]: r["cents"] for r in booked["receipts"]},
                    {"meal-17": 2000, "meal-19": 2000, "rail-104": 1000, "parking-4": 500},
                )

    async def test_two_successors_find_an_unbooked_submission_at_the_same_time(self):
        record = self.directory / "submission.sqlite"
        saved = prepare_submission(record, SOURCE_RECEIPTS)
        ledger = self.directory / "claims.sqlite"
        self.assertEqual(ledger_totals(ledger), (0, 0))
        manifest = self.directory / "receipts.json"
        manifest.write_text(json.dumps([[r.receipt_id, r.cents] for r in SOURCE_RECEIPTS]))
        both_read = Barrier(2, timeout=8)

        def hold_empty_read(path, claim_id):
            snapshot = lookup_claim(path, claim_id)
            if snapshot["status"] == "not_found":
                both_read.wait()
            return snapshot

        requests = []
        async with AsyncExitStack() as services:
            reporter = await serve_expenses(services, SOURCE_RECEIPTS)
            booking, attempts = await services.enter_async_context(
                booking_service(reporter, ledger, request_hashes=requests)
            )
            reader = await services.enter_async_context(receipt_service(ledger))
            with patch("receipt_service.lookup_claim", side_effect=hold_empty_read):
                results = await asyncio.gather(
                    _run_client(record, booking, manifest, reader),
                    _run_client(record, booking, manifest, reader),
                )
        for code, result in results:
            self.assertEqual((code, result["lookup"]), (0, "not_found"))
            self.assertEqual(result["outcome"]["status"], "confirmed")
            self.assertEqual(result["outcome"]["claim_id"], saved.claim_id)
        self.assertEqual(requests, [hashlib.sha256(saved.payload).hexdigest()] * 2)
        self.assertCountEqual([a["booking"] for a in attempts], ["booked", "already_booked"])
        self.assertEqual(ledger_totals(ledger), (1, 5500))

    async def test_trial_checks_all_paths_before_starting(self):
        for name in (
            "receipts.json",
            "current-receipts.json",
            "submission.sqlite",
            "claims.sqlite",
        ):
            with self.subTest(name=name):
                directory = self.directory / name
                directory.mkdir()
                existing = directory / name
                existing.write_bytes(b"keep this file")
                with self.assertRaises(FileExistsError):
                    await run_client_trial(directory, "before_commit")
                self.assertEqual(list(directory.iterdir()), [existing])
                self.assertEqual(existing.read_bytes(), b"keep this file")

    async def test_mismatched_initial_manifest_rejected_before_booking(self):
        rail, lunch, dinner, parking = SOURCE_RECEIPTS
        cases = {
            "replaced_receipt": (rail, lunch, Receipt("other-meal", 2000), parking),
            "swapped_amounts": (
                Receipt(rail.receipt_id, lunch.cents),
                Receipt(lunch.receipt_id, rail.cents),
                dinner,
                parking,
            ),
        }
        ledger = self.directory / "claims.sqlite"
        self.assertEqual(ledger_totals(ledger), (0, 0))
        async with AsyncExitStack() as services:
            reporter = await serve_expenses(services, SOURCE_RECEIPTS)
            requests = []
            booking, attempts = await services.enter_async_context(
                booking_service(reporter, ledger, request_hashes=requests)
            )
            reader = await services.enter_async_context(receipt_service(ledger))
            for name, mismatched in cases.items():
                with self.subTest(case=name):
                    record = self.directory / f"{name}.sqlite"
                    saved = prepare_submission(record, mismatched)
                    with self.assertRaises(grpc.aio.AioRpcError) as first:
                        await send_booking_bytes(booking, saved.payload)
                    self.assertEqual(first.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)
                    self.assertEqual(ledger_totals(ledger), (0, 0))
                    with self.assertRaises(grpc.aio.AioRpcError) as retry:
                        await recover_submission(record, reader, booking, mismatched)
                    self.assertEqual(retry.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)
                    self.assertEqual(requests, [hashlib.sha256(saved.payload).hexdigest()] * 2)

                    requests.clear()
                    changed = await recover_submission(record, reader, booking, SOURCE_RECEIPTS)
                    self.assertEqual(changed["outcome"]["status"], "conflict")
                    self.assertEqual(requests, [])
                    self.assertEqual(attempts, [])
                    self.assertEqual(ledger_totals(ledger), (0, 0))

    async def test_successful_replay_without_a_visible_receipt_is_unknown(self):
        record = self.directory / "submission.sqlite"
        saved = prepare_submission(record, SOURCE_RECEIPTS)
        ledger = self.directory / "claims.sqlite"
        stale = self.directory / "stale.sqlite"
        self.assertEqual(ledger_totals(stale), (0, 0))
        async with AsyncExitStack() as services:
            reporter = await serve_expenses(services, SOURCE_RECEIPTS)
            booking, attempts = await services.enter_async_context(
                booking_service(reporter, ledger)
            )
            reader = await services.enter_async_context(receipt_service(stale))
            result = await recover_submission(record, reader, booking, SOURCE_RECEIPTS)
            self.assertEqual(result["outcome"], {"claim_id": saved.claim_id, "status": "unknown"})
            self.assertEqual(len(attempts), 1)
        self.assertEqual(ledger_totals(ledger), (1, 5500))

    async def test_replaced_receipt_blocks_resubmission(self):
        rail, meal, _, parking = SOURCE_RECEIPTS
        result = await run_client_trial(
            self.directory,
            "before_commit",
            current_receipts=(rail, meal, Receipt("new-meal", 2000), parking),
        )
        (recovery,) = result["recoveries"]
        self.assertEqual(recovery["outcome"]["status"], "conflict")
        self.assertEqual(recovery["request_hashes"], [])
        self.assertEqual(ledger_totals(self.directory / "claims.sqlite"), (0, 0))

    async def test_missing_or_damaged_evidence_does_not_trigger_a_send(self):
        record = self.directory / "client.sqlite"
        missing = self.directory / "missing.sqlite"
        requests = []
        async with AsyncExitStack() as services:
            reporter = await serve_expenses(services, SOURCE_RECEIPTS)
            address, _ = await services.enter_async_context(
                booking_service(reporter, missing, request_hashes=requests)
            )
            reader = await services.enter_async_context(receipt_service(missing))
            with self.assertRaises(sqlite3.Error):
                await recover_submission(record, reader, address, SOURCE_RECEIPTS)
            self.assertFalse(record.exists())
            prepare_submission(record, SOURCE_RECEIPTS)
            with self.assertRaises(grpc.aio.AioRpcError) as unavailable:
                await recover_submission(record, reader, address, SOURCE_RECEIPTS)
            self.assertEqual(unavailable.exception.code(), grpc.StatusCode.UNAVAILABLE)
            self.assertFalse(missing.exists())
            record.write_bytes(b"not a database")
            with self.assertRaises(sqlite3.Error):
                await recover_submission(record, reader, address, SOURCE_RECEIPTS)
            self.assertEqual(requests, [])
