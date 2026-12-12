import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import grpc
from a2a.types import a2a_pb2 as pb, a2a_pb2_grpc as rpc
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.struct_pb2 import Value

from booking_crash import CLAIM_ID, CRASH_CODE
from booking_retry import send_booking_bytes
from claim_ledger import book_claim, ledger_totals
from claim_status import lookup_claim
from receipt_service import receipt_service, reconcile_claim
from remote_recovery import run_remote_recovery
from report_review import (
    RPC_METADATA,
    RPC_TIMEOUT,
    SOURCE_RECEIPTS,
    Receipt,
    serve_expenses,
)
from test_claim_ledger import expense_task


class RemoteRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    async def test_remote_decision_after_a_lost_booking_reply(self):
        substituted = (
            Receipt("meal-other", 2000),
            Receipt("meal-17", 2000),
            Receipt("rail-104", 1000),
            Receipt("parking-4", 500),
        )
        reordered = tuple(reversed(SOURCE_RECEIPTS))
        cases = (
            ("before_commit", reordered, "not_found", 1, "confirmed"),
            ("after_commit", SOURCE_RECEIPTS, "confirmed", 0, "confirmed"),
            ("after_commit", substituted, "conflict", 0, "conflict"),
        )
        for boundary, manifest, first, count, outcome in cases:
            with self.subTest(boundary=boundary, first=first):
                directory = self.directory / first
                directory.mkdir()
                result = await run_remote_recovery(directory, boundary, manifest)
                self.assertEqual(result["exit"]["client_status"], "UNAVAILABLE")
                self.assertEqual(result["exit"]["code"], CRASH_CODE)
                self.assertEqual(result["first_lookup"]["status"], first)
                self.assertEqual(result["outcome"]["status"], outcome)
                self.assertEqual(len(result["retry_attempts"]), count)
                if count:
                    (retry,) = result["retry_attempts"]
                    self.assertEqual(
                        (retry["claim_id"], retry["booking"]), (CLAIM_ID, "booked")
                    )
                    self.assertTrue(retry["task_id"])
                    self.assertEqual(
                        retry["request_sha256"], result["submitted_sha256"]
                    )
                ledger = directory / "claims.sqlite"
                self.assertEqual(ledger_totals(ledger), (1, 5500))
                original = lookup_claim(ledger, CLAIM_ID)
                if outcome == "confirmed":
                    self.assertEqual(
                        result["outcome"], {**original, "status": "confirmed"}
                    )
                else:
                    self.assertEqual(
                        result["outcome"], {"claim_id": CLAIM_ID, "status": "conflict"}
                    )
                    self.assertIn(
                        {"receipt_id": "meal-19", "cents": 2000}, original["receipts"]
                    )

    async def test_changed_client_evidence_blocks_retry_after_not_found(self):
        rail, meal, _, parking = SOURCE_RECEIPTS
        manifest = (rail, meal, Receipt("other-meal", 2000), parking)
        with patch(
            "remote_recovery.send_booking_bytes", wraps=send_booking_bytes
        ) as resend:
            result = await run_remote_recovery(self.directory, "before_commit", manifest)
        resend.assert_not_called()
        self.assertEqual(
            result["first_lookup"], {"claim_id": CLAIM_ID, "status": "not_found"}
        )
        self.assertEqual(
            result["outcome"], {"claim_id": CLAIM_ID, "status": "conflict"}
        )
        self.assertEqual(result["retry_attempts"], [])
        self.assertEqual(ledger_totals(self.directory / "claims.sqlite"), (0, 0))

    async def test_retry_with_substituted_reporter_leaves_the_ledger_empty(self):
        rail, meal, _, parking = SOURCE_RECEIPTS
        manifest = (rail, meal, Receipt("other-meal", 2000), parking)
        reporter_manifests = iter((SOURCE_RECEIPTS, manifest))

        async def start_reporter(stack, _receipts):
            return await serve_expenses(stack, next(reporter_manifests))

        with patch("remote_recovery.serve_expenses", side_effect=start_reporter):
            with self.assertRaises(grpc.aio.AioRpcError) as rejected:
                await run_remote_recovery(
                    self.directory, "before_commit", SOURCE_RECEIPTS
                )
        self.assertEqual(rejected.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(ledger_totals(self.directory / "claims.sqlite"), (0, 0))

    async def test_unreadable_ledger_stops_recovery_without_retry(self):
        with (
            patch("receipt_service.lookup_claim", side_effect=OSError("read failed")),
            patch("remote_recovery.send_booking_bytes", wraps=send_booking_bytes) as resend,
            self.assertRaises(grpc.aio.AioRpcError) as failed,
        ):
            await run_remote_recovery(self.directory, "before_commit", SOURCE_RECEIPTS)
        self.assertEqual(failed.exception.code(), grpc.StatusCode.UNAVAILABLE)
        resend.assert_not_called()
        self.assertEqual(ledger_totals(self.directory / "claims.sqlite"), (0, 0))

    async def test_wire_preserves_exact_cents_and_request_context(self):
        large = 2**63 + 1
        manifest = (Receipt("a", large), Receipt("b", large), Receipt("c", 0))
        ledger = self.directory / "ledger.sqlite"
        task = expense_task("task", manifest)
        book_claim(
            ledger,
            "trip",
            task,
            expected_task_id=task.id,
            limit_cents=2 * large,
            source_receipts=manifest,
        )
        before = ledger.read_bytes()
        async with receipt_service(ledger) as address:
            async with grpc.aio.insecure_channel(address) as channel:
                request = pb.SendMessageRequest(
                    message=pb.Message(
                        role=pb.Role.ROLE_USER,
                        message_id="inquiry-1",
                        context_id="trip-context",
                        metadata={"claim_id": "trip"},
                        parts=[pb.Part(text="Read the receipt.")],
                    )
                )
                reply = await rpc.A2AServiceStub(channel).SendMessage(
                    request, metadata=RPC_METADATA, timeout=RPC_TIMEOUT
                )
            self.assertEqual(reply.message.context_id, "trip-context")
            data = MessageToDict(reply.message.parts[0].data)
            self.assertEqual(data["total_cents"], "18446744073709551618")
            self.assertEqual(
                [row["cents"] for row in data["receipts"]],
                ["9223372036854775809", "9223372036854775809", "0"],
            )
            confirmed = await reconcile_claim(
                address, "trip", tuple(reversed(manifest))
            )
            self.assertEqual(confirmed["status"], "confirmed")
            self.assertEqual(confirmed["total_cents"], 18446744073709551618)
            shifted = (
                Receipt("a", large + 1),
                Receipt("b", large - 1),
                Receipt("c", 0),
            )
            self.assertEqual(
                await reconcile_claim(address, "trip", shifted),
                {"claim_id": "trip", "status": "conflict"},
            )
        self.assertEqual(ledger.read_bytes(), before)

    async def test_lookup_failure_and_invalid_input_do_not_return_not_found(self):
        ledger = self.directory / "missing.sqlite"
        async with receipt_service(ledger) as address:
            with self.assertRaises(grpc.aio.AioRpcError) as missing:
                await reconcile_claim(address, "trip", SOURCE_RECEIPTS)
            self.assertEqual(missing.exception.code(), grpc.StatusCode.UNAVAILABLE)
            self.assertFalse(ledger.exists())
            ledger_totals(ledger)
            self.assertEqual(
                await reconcile_claim(address, "trip", SOURCE_RECEIPTS),
                {"claim_id": "trip", "status": "not_found"},
            )
            for manifest in (
                (),
                (Receipt("a", 0), Receipt("a", 0)),
                (Receipt("a", True),),
            ):
                with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                    await reconcile_claim(address, "trip", manifest)

    async def test_client_rejects_a_malformed_wire_reply(self):
        class Peer(rpc.A2AServiceServicer):
            async def SendMessage(self, request, context):
                return pb.SendMessageResponse(
                    message=pb.Message(
                        role=pb.Role.ROLE_AGENT,
                        context_id="c",
                        message_id="m",
                        parts=[pb.Part(data=ParseDict(self.payload, Value()))],
                    )
                )

        peer = Peer()
        server = grpc.aio.server()
        rpc.add_A2AServiceServicer_to_server(peer, server)
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        self.addAsyncCleanup(server.stop, 0)
        row = {"receipt_id": "a", "cents": "7"}
        booked = {
            "claim_id": "trip",
            "status": "booked",
            "total_cents": "7",
            "receipts": [row],
        }
        for payload in (
            {**booked, "claim_id": "elsewhere"},
            {**booked, "status": "not_found"},
            {**booked, "total_cents": "8"},
            {**booked, "receipts": [row, row], "total_cents": "14"},
            {**booked, "receipts": [{**row, "cents": 7}]},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                peer.payload = payload
                await reconcile_claim(f"127.0.0.1:{port}", "trip", (Receipt("a", 7),))


if __name__ == "__main__":
    unittest.main()
