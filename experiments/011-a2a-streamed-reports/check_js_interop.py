"""Check what each gRPC client received from a reporter written in the other language."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import json
from pathlib import Path
import subprocess
import unittest
from uuid import uuid4

import grpc
from a2a.types import a2a_pb2 as pb, a2a_pb2_grpc as rpc
from google.protobuf.json_format import ParseDict

from report_review import (
    REPORT_ID, RPC_METADATA, RPC_TIMEOUT, SOURCE_RECEIPTS, Receipt, review_task, serve_expenses,
)


PEER = Path(__file__).with_name("grpc_peer.mjs")
rail, meal_a, meal_b, parking = SOURCE_RECEIPTS
CASES = (
    # Each case specifies the rows the reporter sends and the independently expected total.
    ("original", SOURCE_RECEIPTS, 5500),
    ("reordered", (meal_b, rail, parking, meal_a), 5500),
    ("missing_meal", (rail, meal_a, parking), None),
    ("repeat_cheaper", (rail, meal_a, parking, parking), None),
    ("repeat_same_amount", (rail, meal_a, meal_a, parking), None),
    ("swap_amounts", (
        Receipt(rail.receipt_id, parking.cents), meal_a, meal_b, Receipt(parking.receipt_id, rail.cents),
    ), None),
)


@asynccontextmanager
async def javascript_reporter():
    reports = {
        name: [(r.receipt_id, r.cents) for r in receipts]
        for name, receipts, _ in CASES
    }
    process = await asyncio.create_subprocess_exec(
        "node", str(PEER), "serve", json.dumps(reports),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    try:
        line = await asyncio.wait_for(process.stdout.readline(), timeout=20)
        if not line:
            raise RuntimeError("The JavaScript reporter exited before publishing an address.")
        yield json.loads(line)["address"]
    finally:
        process.stdin.close()
        try:
            code = await asyncio.wait_for(process.wait(), timeout=5)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
        if code:
            raise RuntimeError(f"The JavaScript reporter exited with code {code}.")


class CrossLanguageReceipts(unittest.IsolatedAsyncioTestCase):
    def check_report(self, events, stored, receipts, expected_total):
        self.assertTrue(events and events[0].HasField("task"), "Missing initial task")
        initial = events[0].task
        self.assertTrue(initial.id)
        self.assertTrue(initial.context_id)
        self.assertEqual((stored.id, stored.context_id), (initial.id, initial.context_id))
        self.assertEqual(stored.status.state, pb.TaskState.TASK_STATE_COMPLETED)
        final = events[-1]
        if final.HasField("task"):
            final_id, final_status = final.task.id, final.task.status
        else:
            self.assertTrue(final.HasField("status_update"), "Missing terminal task status")
            final_id, final_status = final.status_update.task_id, final.status_update.status
        self.assertEqual((final_id, final_status.state), (initial.id, pb.TaskState.TASK_STATE_COMPLETED))
        updates = [event.artifact_update for event in events if event.HasField("artifact_update")]
        self.assertEqual(len(updates), len(receipts))
        for index, (update, receipt) in enumerate(zip(updates, receipts, strict=True)):
            self.assertEqual((update.task_id, update.context_id), (initial.id, initial.context_id))
            self.assertEqual(update.artifact.artifact_id, REPORT_ID)
            self.assertEqual(update.append, index > 0)
            self.assertEqual(update.last_chunk, index == len(receipts) - 1)
            self.assertEqual(len(update.artifact.parts), 1)
            part = update.artifact.parts[0]
            self.assertEqual((part.metadata["receipt_id"], part.text), (receipt.receipt_id, str(receipt.cents)))

        reports = [artifact for artifact in stored.artifacts if artifact.artifact_id == REPORT_ID]
        self.assertEqual(len(reports), 1)
        self.assertEqual(
            [(part.metadata["receipt_id"], part.text) for part in reports[0].parts],
            [(r.receipt_id, str(r.cents)) for r in receipts],
        )
        for limit, valid_decision in [(5000, "over_limit"), (5800, "within_limit")]:
            review = review_task(
                stored, expected_task_id=initial.id, limit_cents=limit, source_receipts=SOURCE_RECEIPTS,
            )
            self.assertEqual((review.total_cents, review.decision), (
                expected_total, valid_decision if expected_total is not None else "unavailable",
            ), review.reason)

    async def test_javascript_reads_python(self):
        for name, receipts, total in CASES:
            with self.subTest(report=name):
                async with AsyncExitStack() as resources:
                    address = await serve_expenses(resources, receipts)
                    # Let the Python gRPC server serve requests while Node consumes the stream.
                    result = await asyncio.to_thread(
                        subprocess.run, ["node", str(PEER), "read", address],
                        stdout=subprocess.PIPE, check=True, timeout=30,
                    )
                    read = json.loads(result.stdout)
                    events = [ParseDict(event, pb.StreamResponse()) for event in read["events"]]
                    self.check_report(events, ParseDict(read["task"], pb.Task()), receipts, total)

    async def test_python_reads_javascript(self):
        async with javascript_reporter() as address, grpc.aio.insecure_channel(address) as channel:
            client = rpc.A2AServiceStub(channel)
            context_id = str(uuid4())

            async def submit(name):
                request = pb.SendMessageRequest(message=pb.Message(
                    message_id=str(uuid4()), context_id=context_id,
                    role=pb.Role.ROLE_USER, parts=[pb.Part(text=name)],
                ))
                stream = client.SendStreamingMessage(request, metadata=RPC_METADATA, timeout=RPC_TIMEOUT)
                return [event async for event in stream]

            streams = await asyncio.gather(*(submit(name) for name, _, _ in CASES))
            task_ids = set()
            for (name, receipts, total), events in zip(reversed(CASES), reversed(streams), strict=True):
                with self.subTest(report=name):
                    self.assertTrue(events and events[0].HasField("task"), "Missing initial task")
                    initial = events[0].task
                    self.assertEqual(initial.context_id, context_id)
                    self.assertNotIn(initial.id, task_ids)
                    task_ids.add(initial.id)
                    stored = await client.GetTask(
                        pb.GetTaskRequest(id=initial.id), metadata=RPC_METADATA, timeout=RPC_TIMEOUT,
                    )
                    self.check_report(events, stored, receipts, total)


if __name__ == "__main__":
    unittest.main(verbosity=2)
