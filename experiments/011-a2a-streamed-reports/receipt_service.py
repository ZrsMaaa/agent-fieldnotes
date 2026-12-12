"""Look up a committed claim over A2A and match it to the submitter's receipts."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import grpc
from a2a.helpers.proto_helpers import new_data_message, new_text_message
from a2a.types import a2a_pb2 as pb
from a2a.types import a2a_pb2_grpc as rpc
from google.protobuf.json_format import MessageToDict

from claim_status import lookup_claim
from report_review import RPC_METADATA, RPC_TIMEOUT, Receipt, receipt_amounts


class _ReceiptService(rpc.A2AServiceServicer):
    def __init__(self, ledger_path: Path):
        self.ledger_path = ledger_path

    async def SendMessage(
        self, request: pb.SendMessageRequest, context: grpc.aio.ServicerContext
    ) -> pb.SendMessageResponse:
        message = request.message
        field = message.metadata.fields.get("claim_id")
        claim_id = field.string_value if field is not None else ""
        if (
            not claim_id.strip()
            or message.role != pb.Role.ROLE_USER
            or not message.message_id.strip()
            or len(message.parts) != 1
            or not message.parts[0].text.strip()
        ):
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "A user message with a message ID, one text part and a claim_id is required.",
            )
        try:
            result = await asyncio.to_thread(lookup_claim, self.ledger_path, claim_id)
        except (sqlite3.Error, OSError, ValueError):
            await context.abort(
                grpc.StatusCode.UNAVAILABLE, "Could not read the claim ledger."
            )

        if result["status"] == "booked":
            # Protobuf Value stores JSON numbers as doubles. Use decimal text for cents.
            result["total_cents"] = str(result["total_cents"])
            for row in result["receipts"]:
                row["cents"] = str(row["cents"])
        return pb.SendMessageResponse(
            message=new_data_message(
                result,
                media_type="application/json",
                context_id=message.context_id or str(uuid4()),
            )
        )


@asynccontextmanager
async def receipt_service(ledger_path: Path):
    """Serve read-only receipt inquiries on an ephemeral loopback gRPC port."""
    server = grpc.aio.server()
    rpc.add_A2AServiceServicer_to_server(_ReceiptService(ledger_path), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        yield f"127.0.0.1:{port}"
    finally:
        await server.stop(0)


def _wire_cents(value) -> int:
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise ValueError("Receipt amounts must be nonnegative ASCII decimal strings.")
    return int(value)


def _reconcile_reply(
    reply: pb.SendMessageResponse, claim_id: str, expected: dict[str, int]
) -> dict:
    message = reply.message
    if (
        message.role != pb.Role.ROLE_AGENT
        or not message.message_id.strip()
        or not message.context_id.strip()
        or len(message.parts) != 1
        or message.parts[0].data.WhichOneof("kind") != "struct_value"
    ):
        raise ValueError("Expected an agent message with one structured receipt.")
    data = MessageToDict(message.parts[0].data)
    if data.get("claim_id") != claim_id:
        raise ValueError("The receipt reply identifies a different claim.")
    if data.get("status") == "not_found":
        if "receipts" in data or "total_cents" in data:
            raise ValueError("A not_found response must not contain booked amounts.")
        return {"claim_id": claim_id, "status": "not_found"}
    if data.get("status") != "booked" or not isinstance(data.get("receipts"), list):
        raise ValueError("Expected a booked receipt list or a not_found response.")

    receipts = []
    for row in data["receipts"]:
        if not isinstance(row, dict) or "receipt_id" not in row:
            raise ValueError("Each booked receipt must be an object with a receipt ID.")
        receipts.append(Receipt(row["receipt_id"], _wire_cents(row.get("cents"))))
    received = receipt_amounts(receipts)
    total = _wire_cents(data.get("total_cents"))
    if total != sum(received.values()):
        raise ValueError(
            "The booked total differs from the sum of the receipt amounts."
        )
    if received != expected:
        return {"claim_id": claim_id, "status": "conflict"}
    return {
        "claim_id": claim_id,
        "status": "confirmed",
        "total_cents": total,
        "receipts": [
            {"receipt_id": key, "cents": received[key]} for key in sorted(received)
        ],
    }


async def reconcile_claim(
    address: str, claim_id: str, expected_receipts: tuple[Receipt, ...]
) -> dict:
    """Ask the ledger agent for a receipt and compare every ID and amount."""
    if not isinstance(claim_id, str) or not claim_id.strip():
        raise ValueError("A nonempty claim ID is required.")
    expected = receipt_amounts(expected_receipts)
    message = new_text_message(
        "Look up the receipts for this claim.", role=pb.Role.ROLE_USER
    )
    message.metadata["claim_id"] = claim_id
    async with grpc.aio.insecure_channel(address) as channel:
        reply = await rpc.A2AServiceStub(channel).SendMessage(
            pb.SendMessageRequest(message=message),
            metadata=RPC_METADATA,
            timeout=RPC_TIMEOUT,
        )
    return _reconcile_reply(reply, claim_id, expected)
