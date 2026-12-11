import sqlite3
import tempfile
import unittest
from contextlib import AsyncExitStack, closing
from pathlib import Path

import grpc
from a2a.types import a2a_pb2 as pb, a2a_pb2_grpc as rpc

from booking_retry import booking_service, run_booking_trial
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
        self.assertEqual(result["after_first_commit"], {"count": 1, "total_cents": 5500})
        self.assertEqual(retry["claim_id"], first["claim_id"])
        self.assertEqual(retry["message_id"], first["message_id"])
        self.assertNotEqual(first["message_id"], first["claim_id"])
        self.assertEqual(first["request_sha256"], result["request_sha256"])
        self.assertEqual(retry["request_sha256"], result["request_sha256"])
        self.assertTrue(first["task_id"] and retry["task_id"])
        self.assertNotEqual(first["task_id"], retry["task_id"])
        self.assertEqual([first.get("reviewed_cents"), retry.get("reviewed_cents")], [5500, 5500])
        self.assertEqual(retry["booking"], "already_booked")
        self.assertEqual(result["retry_client"], {
            "status": "OK", "booking": "already_booked", "task_id": retry["task_id"],
        })
        self.assertEqual(result["claim_ledger"], {"count": 1, "total_cents": 5500})
        self.assertEqual(result["task_id_control"], {"count": 2, "total_cents": 11000})
        self.assertEqual(ledger_totals(self.claims), (1, 5500))
        with closing(sqlite3.connect(self.control)) as control:
            rows = dict(control.execute("SELECT task_id, cents FROM task_bookings"))
        self.assertEqual(rows, {first["task_id"]: 5500, retry["task_id"]: 5500})

    async def test_booking_uses_the_wire_claim_id_even_when_message_ids_change_or_repeat(self):
        async with AsyncExitStack() as resources:
            reporter = await serve_expenses(resources, SOURCE_RECEIPTS)
            address, _ = await resources.enter_async_context(
                booking_service(reporter, self.claims)
            )
            channel = await resources.enter_async_context(grpc.aio.insecure_channel(address))
            client = rpc.A2AServiceStub(channel)

            def submit(claim_id, message_id):
                return client.SendMessage(pb.SendMessageRequest(message=pb.Message(
                    role=pb.Role.ROLE_USER, message_id=message_id,
                    parts=[pb.Part(text="Send the expense report.")],
                    metadata={"claim_id": claim_id},
                )), metadata=RPC_METADATA, timeout=RPC_TIMEOUT)

            for message_id, expected in [("message-1", "booked"), ("message-2", "already_booked")]:
                call = submit("claim-a", message_id)
                reply = await call
                original = reply.task.history[0]
                self.assertEqual(
                    (original.message_id, original.metadata["claim_id"]), (message_id, "claim-a")
                )
                self.assertEqual((await call.trailing_metadata())["booking-outcome"], expected)
            with self.assertRaises(grpc.aio.AioRpcError) as conflict:
                await submit("claim-b", "message-2")
            self.assertEqual(conflict.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(ledger_totals(self.claims), (1, 5500))

    async def test_same_total_with_a_substituted_receipt_never_reaches_the_booking(self):
        rail, lunch, _, parking = SOURCE_RECEIPTS
        with self.assertRaises(grpc.aio.AioRpcError) as rejected:
            await run_booking_trial(
                self.claims, self.control, reported_receipts=(rail, lunch, lunch, parking)
            )
        self.assertEqual(rejected.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(ledger_totals(self.claims), (0, 0))


if __name__ == "__main__":
    unittest.main()
