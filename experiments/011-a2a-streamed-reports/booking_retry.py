"""Retry an identical A2A expense claim after losing the committed booking's reply."""

import asyncio
import hashlib
import json
import sqlite3
from contextlib import AsyncExitStack, asynccontextmanager, closing
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

import grpc
from a2a.types import a2a_pb2 as pb
from a2a.types import a2a_pb2_grpc as rpc

from claim_ledger import book_claim, ledger_totals
from claim_status import lookup_claim
from report_review import (
    RPC_METADATA,
    RPC_TIMEOUT,
    SOURCE_RECEIPTS,
    Receipt,
    review_task,
    serve_expenses,
)
from submission_record import manifest_digest

LIMIT_CENTS = 5800
A2A_SERVICE_NAME = pb.DESCRIPTOR.services_by_name["A2AService"].full_name
SEND_MESSAGE_METHOD = f"/{A2A_SERVICE_NAME}/SendMessage"
LOST_REPLY = "Injected reply loss after the booking commit."


class BookingService:
    def __init__(
        self, reporter: rpc.A2AServiceStub, claims: Path, lose_next_reply: bool,
        request_hashes: list[str] | None = None,
    ):
        self.reporter = reporter
        self.claims = claims
        self.lose_next_reply = lose_next_reply
        self.request_hashes = request_hashes
        self.attempts = []

    async def SendMessage(
        self,
        payload: bytes,
        context: grpc.aio.ServicerContext,
    ) -> pb.SendMessageResponse:
        request_sha256 = hashlib.sha256(payload).hexdigest()
        if self.request_hashes is not None:
            # Count incoming calls even when validation fails or the process exits.
            self.request_hashes.append(request_sha256)
        request = pb.SendMessageRequest.FromString(payload)
        value = request.message.metadata.fields.get("claim_id")
        claim_id = value.string_value if value is not None else ""
        if not claim_id.strip():
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "Missing claim_id in message metadata.",
            )

        # Older trials send only a claim ID. Durable submissions also bind the source.
        digest = request.metadata.fields.get("receipt_manifest_sha256")
        if digest is not None and digest.string_value != manifest_digest(SOURCE_RECEIPTS):
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "The submitter's receipts differ from the booking source.",
            )

        reply = await self.reporter.SendMessage(
            request, metadata=RPC_METADATA, timeout=RPC_TIMEOUT
        )
        if not reply.HasField("task") or not reply.task.id:
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION, "The reporter returned no task ID."
            )
        task_id = reply.task.id
        stored = await self.reporter.GetTask(
            pb.GetTaskRequest(id=task_id),
            metadata=RPC_METADATA,
            timeout=RPC_TIMEOUT,
        )
        try:
            outcome = await asyncio.to_thread(
                book_claim,
                self.claims,
                claim_id,
                stored,
                expected_task_id=task_id,
                limit_cents=LIMIT_CENTS,
                source_receipts=SOURCE_RECEIPTS,
            )
        except ValueError as error:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, str(error))

        self.attempts.append(
            {
                "claim_id": claim_id,
                "message_id": request.message.message_id,
                "request_sha256": request_sha256,
                "task_id": task_id,
                "booking": outcome,
            }
        )
        if self.lose_next_reply:
            self.lose_next_reply = False
            await context.abort(grpc.StatusCode.UNAVAILABLE, LOST_REPLY)
        context.set_trailing_metadata((("booking-outcome", outcome),))
        return reply


@asynccontextmanager
async def booking_service(
    reporter: str,
    claims: Path,
    *,
    listen: str = "127.0.0.1:0",
    lose_next_reply: bool = False,
    request_hashes: list[str] | None = None,
):
    async with grpc.aio.insecure_channel(reporter) as channel:
        booking = BookingService(rpc.A2AServiceStub(channel), claims, lose_next_reply, request_hashes)
        server = grpc.aio.server()
        send_message = grpc.unary_unary_rpc_method_handler(
            booking.SendMessage,
            response_serializer=pb.SendMessageResponse.SerializeToString,
        )
        service_handler = grpc.method_handlers_generic_handler(
            A2A_SERVICE_NAME, {"SendMessage": send_message}
        )
        server.add_generic_rpc_handlers((service_handler,))
        port = server.add_insecure_port(listen)
        await server.start()
        try:
            yield f"127.0.0.1:{port}", booking.attempts
        finally:
            await server.stop(0)


async def send_booking_bytes(address: str, payload: bytes) -> dict:
    """Send the serialized request without rebuilding it on retry."""
    async with grpc.aio.insecure_channel(
        address, options=(("grpc.enable_retries", 0),)
    ) as channel:
        send = channel.unary_unary(
            SEND_MESSAGE_METHOD,
            response_deserializer=pb.SendMessageResponse.FromString,
        )
        call = send(payload, metadata=RPC_METADATA, timeout=RPC_TIMEOUT)
        reply = await call
        return {
            "status": (await call.code()).name,
            "task_id": reply.task.id,
            "booking": (await call.trailing_metadata())["booking-outcome"],
        }


async def _task_id_control(
    reporter: str,
    path: Path,
    task_ids: list[str],
) -> tuple[dict[str, int], dict[str, int]]:
    """Independently post each verified reporter task once, using its task ID as the key."""
    rows = []
    async with grpc.aio.insecure_channel(reporter) as channel:
        reviewer = rpc.A2AServiceStub(channel)
        for task_id in task_ids:
            stored = await reviewer.GetTask(
                pb.GetTaskRequest(id=task_id),
                metadata=RPC_METADATA,
                timeout=RPC_TIMEOUT,
            )
            review = review_task(
                stored,
                expected_task_id=task_id,
                limit_cents=LIMIT_CENTS,
                source_receipts=SOURCE_RECEIPTS,
            )
            if review.total_cents is None or review.decision != "within_limit":
                raise ValueError(review.reason or review.decision)
            rows.append((task_id, review.total_cents))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS task_bookings (task_id TEXT PRIMARY KEY, cents INTEGER NOT NULL)
        """)
        db.executemany(
            "INSERT INTO task_bookings (task_id, cents) VALUES (?, ?) ON CONFLICT(task_id) DO NOTHING",
            rows,
        )
        count, total = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(cents), 0) FROM task_bookings"
        ).fetchone()
    return {"count": count, "total_cents": total}, dict(rows)


def _claim_totals(path: Path) -> dict:
    count, total = ledger_totals(path)
    return {"count": count, "total_cents": total}


async def run_booking_trial(
    claims: Path,
    control: Path,
    *,
    reported_receipts: tuple[Receipt, ...] = SOURCE_RECEIPTS,
) -> dict:
    """Run with two empty database paths. The reporter stays up across the booking-server restart."""
    claim_id = "expense-55"
    payload = pb.SendMessageRequest(
        message=pb.Message(
            role=pb.Role.ROLE_USER,
            message_id="submit-55",
            metadata={"claim_id": claim_id},
            parts=[pb.Part(text="Send the expense report.")],
        )
    ).SerializeToString(deterministic=True)
    async with AsyncExitStack() as resources:
        reporter = await serve_expenses(resources, reported_receipts)
        first_service = booking_service(reporter, claims, lose_next_reply=True)
        async with first_service as (address, first_attempts):
            try:
                await send_booking_bytes(address, payload)
            except grpc.aio.AioRpcError as error:
                if (
                    error.code() != grpc.StatusCode.UNAVAILABLE
                    or error.details() != LOST_REPLY
                ):
                    raise
                first_client = {"status": error.code().name, "detail": error.details()}
            else:
                raise RuntimeError(
                    "The first client unexpectedly received the booking reply."
                )
            after_first = _claim_totals(claims)

        receipt = await asyncio.to_thread(lookup_claim, claims, claim_id)
        restarted = booking_service(reporter, claims, listen=address)
        async with restarted as (retry_address, retry_attempts):
            retry_client = await send_booking_bytes(retry_address, payload)
        attempts = first_attempts + retry_attempts
        control_totals, reviewed_cents = await _task_id_control(
            reporter,
            control,
            [attempt["task_id"] for attempt in attempts],
        )
        for attempt in attempts:
            attempt["reviewed_cents"] = reviewed_cents[attempt["task_id"]]

    return {
        "sdk_version": version("a2a-sdk"),
        "request_sha256": hashlib.sha256(payload).hexdigest(),
        "first_client": first_client,
        "after_first_commit": after_first,
        "receipt_after_lost_reply": receipt,
        "restart": {
            "component": "booking gRPC server",
            "address": retry_address,
            "same_process": True,
        },
        "retry_client": retry_client,
        "attempts": attempts,
        "claim_ledger": _claim_totals(claims),
        "task_id_control": control_totals,
    }


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        result = asyncio.run(
            run_booking_trial(
                directory / "claims.sqlite",
                directory / "task-ids.sqlite",
            )
        )
        print(json.dumps(result, indent=2))
