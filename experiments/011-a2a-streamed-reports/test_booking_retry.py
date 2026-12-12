import asyncio
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import AsyncExitStack, closing
from pathlib import Path
from unittest.mock import patch

import grpc
from a2a.types import a2a_pb2 as pb
from a2a.types import a2a_pb2_grpc as rpc

import booking_retry
from booking_retry import booking_service, run_booking_trial, send_booking_bytes
from claim_ledger import ledger_totals
from report_review import RPC_METADATA, RPC_TIMEOUT, SOURCE_RECEIPTS, serve_expenses


class BookingRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.claims = directory / "claims.sqlite"
        self.control = directory / "task-ids.sqlite"

    async def test_lost_reply_retries_two_real_tasks_but_commits_one_claim(self):
        result = await run_booking_trial(self.claims, self.control)

        first, retry = result["attempts"]
        self.assertEqual(result["first_client"]["status"], "UNAVAILABLE")
        self.assertEqual(first["booking"], "booked")
        self.assertEqual(
            result["after_first_commit"], {"count": 1, "total_cents": 5500}
        )
        receipt = result["receipt_after_lost_reply"]
        self.assertEqual(
            (receipt["status"], receipt["claim_id"], receipt["total_cents"]),
            ("booked", first["claim_id"], 5500),
        )
        self.assertEqual(retry["claim_id"], first["claim_id"])
        self.assertEqual(retry["message_id"], first["message_id"])
        self.assertNotEqual(first["message_id"], first["claim_id"])
        self.assertEqual(first["request_sha256"], result["request_sha256"])
        self.assertEqual(retry["request_sha256"], result["request_sha256"])
        self.assertTrue(first["task_id"] and retry["task_id"])
        self.assertNotEqual(first["task_id"], retry["task_id"])
        self.assertEqual(
            [first.get("reviewed_cents"), retry.get("reviewed_cents")], [5500, 5500]
        )
        self.assertEqual(retry["booking"], "already_booked")
        self.assertEqual(
            result["retry_client"],
            {
                "status": "OK",
                "booking": "already_booked",
                "task_id": retry["task_id"],
            },
        )
        self.assertEqual(result["claim_ledger"], {"count": 1, "total_cents": 5500})
        self.assertEqual(result["task_id_control"], {"count": 2, "total_cents": 11000})
        self.assertEqual(ledger_totals(self.claims), (1, 5500))
        with closing(sqlite3.connect(self.control)) as control:
            rows = dict(control.execute("SELECT task_id, cents FROM task_bookings"))
        self.assertEqual(rows, {first["task_id"]: 5500, retry["task_id"]: 5500})

    async def test_booking_hashes_the_received_protobuf_bytes(self):
        message_bytes = pb.SendMessageRequest(
            message=pb.Message(
                role=pb.Role.ROLE_USER,
                message_id="wire-message",
                metadata={"claim_id": "wire-claim"},
                parts=[pb.Part(text="Send the expense report.")],
            ),
        ).SerializeToString()
        metadata_bytes = pb.SendMessageRequest(
            metadata={"source": "wire-test"},
        ).SerializeToString()
        first_payload = message_bytes + metadata_bytes
        second_payload = metadata_bytes + message_bytes
        self.assertNotEqual(first_payload, second_payload)
        self.assertEqual(
            pb.SendMessageRequest.FromString(first_payload),
            pb.SendMessageRequest.FromString(second_payload),
        )

        async with AsyncExitStack() as resources:
            reporter = await serve_expenses(resources, SOURCE_RECEIPTS)
            address, attempts = await resources.enter_async_context(
                booking_service(reporter, self.claims)
            )
            first = await send_booking_bytes(address, first_payload)
            second = await send_booking_bytes(address, second_payload)

        self.assertEqual(
            (first["booking"], second["booking"]), ("booked", "already_booked")
        )
        self.assertEqual(
            [attempt["request_sha256"] for attempt in attempts],
            [
                hashlib.sha256(first_payload).hexdigest(),
                hashlib.sha256(second_payload).hexdigest(),
            ],
        )

    async def test_reconcile_lost_reply_after_both_services_stop(self):
        claim_id = "expense-55"
        async with AsyncExitStack() as resources:
            reporter = await serve_expenses(resources, SOURCE_RECEIPTS)
            address, attempts = await resources.enter_async_context(
                booking_service(reporter, self.claims, lose_next_reply=True)
            )
            channel = await resources.enter_async_context(
                grpc.aio.insecure_channel(address)
            )
            request = pb.SendMessageRequest(
                message=pb.Message(
                    role=pb.Role.ROLE_USER,
                    message_id="submit-once",
                    metadata={"claim_id": claim_id},
                    parts=[pb.Part(text="Send the expense report.")],
                )
            )
            with self.assertRaises(grpc.aio.AioRpcError) as lost:
                await rpc.A2AServiceStub(channel).SendMessage(
                    request, metadata=RPC_METADATA, timeout=RPC_TIMEOUT
                )
            self.assertEqual(lost.exception.code(), grpc.StatusCode.UNAVAILABLE)
            self.assertEqual(lost.exception.details(), booking_retry.LOST_REPLY)

        query = Path(__file__).with_name("claim_status.py")
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-I", "-S", str(query), str(self.claims), claim_id],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {
                "status": "booked",
                "claim_id": claim_id,
                "total_cents": 5500,
                "receipts": [
                    {"receipt_id": "meal-17", "cents": 2000},
                    {"receipt_id": "meal-19", "cents": 2000},
                    {"receipt_id": "parking-4", "cents": 500},
                    {"receipt_id": "rail-104", "cents": 1000},
                ],
            },
        )
        self.assertEqual([attempt["booking"] for attempt in attempts], ["booked"])

    async def test_booking_uses_the_wire_claim_id_even_when_message_ids_change_or_repeat(
        self,
    ):
        async with AsyncExitStack() as resources:
            reporter = await serve_expenses(resources, SOURCE_RECEIPTS)
            address, _ = await resources.enter_async_context(
                booking_service(reporter, self.claims)
            )
            channel = await resources.enter_async_context(
                grpc.aio.insecure_channel(address)
            )
            client = rpc.A2AServiceStub(channel)

            def submit(claim_id, message_id):
                return client.SendMessage(
                    pb.SendMessageRequest(
                        message=pb.Message(
                            role=pb.Role.ROLE_USER,
                            message_id=message_id,
                            parts=[pb.Part(text="Send the expense report.")],
                            metadata={"claim_id": claim_id},
                        )
                    ),
                    metadata=RPC_METADATA,
                    timeout=RPC_TIMEOUT,
                )

            for message_id, expected in [
                ("message-1", "booked"),
                ("message-2", "already_booked"),
            ]:
                call = submit("claim-a", message_id)
                reply = await call
                original = reply.task.history[0]
                self.assertEqual(
                    (original.message_id, original.metadata["claim_id"]),
                    (message_id, "claim-a"),
                )
                self.assertEqual(
                    (await call.trailing_metadata())["booking-outcome"], expected
                )
            with self.assertRaises(grpc.aio.AioRpcError) as conflict:
                await submit("claim-b", "message-2")
            self.assertEqual(
                conflict.exception.code(), grpc.StatusCode.FAILED_PRECONDITION
            )
        self.assertEqual(ledger_totals(self.claims), (1, 5500))

    async def test_same_total_with_a_substituted_receipt_never_reaches_the_booking(
        self,
    ):
        rail, lunch, _, parking = SOURCE_RECEIPTS
        with self.assertRaises(grpc.aio.AioRpcError) as rejected:
            await run_booking_trial(
                self.claims,
                self.control,
                reported_receipts=(rail, lunch, lunch, parking),
            )
        self.assertEqual(rejected.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(ledger_totals(self.claims), (0, 0))

    async def test_booking_does_not_block_other_event_loop_callbacks(self):
        started = threading.Event()
        release = threading.Event()
        progress = threading.Event()
        order = []
        order_lock = threading.Lock()
        loop = asyncio.get_running_loop()

        def blocked_book_claim(*args, **kwargs):
            started.set()
            if not release.wait(timeout=5):
                raise AssertionError("The controlled ledger write was not released.")
            return real_book_claim(*args, **kwargs)

        def observe_event_loop():
            started.wait(timeout=5)

            def record_progress():
                with order_lock:
                    order.append("progress")
                progress.set()

            loop.call_soon_threadsafe(record_progress)
            if progress.wait(timeout=5):
                with order_lock:
                    order.append("release")
            else:
                with order_lock:
                    order.append("release")
            release.set()

        async with AsyncExitStack() as resources:
            reporter = await serve_expenses(resources, SOURCE_RECEIPTS)
            address, _ = await resources.enter_async_context(
                booking_service(reporter, self.claims)
            )
            channel = await resources.enter_async_context(
                grpc.aio.insecure_channel(address)
            )
            client = rpc.A2AServiceStub(channel)
            request = pb.SendMessageRequest(
                message=pb.Message(
                    role=pb.Role.ROLE_USER,
                    message_id="message-event-loop",
                    parts=[pb.Part(text="Send the expense report.")],
                    metadata={"claim_id": "claim-event-loop"},
                )
            )
            real_book_claim = booking_retry.book_claim
            watcher = threading.Thread(target=observe_event_loop)
            watcher.start()
            try:
                with patch("booking_retry.book_claim", blocked_book_claim):
                    call = client.SendMessage(
                        request, metadata=RPC_METADATA, timeout=RPC_TIMEOUT
                    )
                    reply = await call
                    self.assertTrue(reply.task.id)
                    self.assertEqual(
                        (await call.trailing_metadata())["booking-outcome"], "booked"
                    )
            finally:
                release.set()
                watcher.join(timeout=5)

        self.assertTrue(progress.is_set())
        self.assertEqual(order, ["progress", "release"])
        self.assertEqual(ledger_totals(self.claims), (1, 5500))


if __name__ == "__main__":
    unittest.main()
