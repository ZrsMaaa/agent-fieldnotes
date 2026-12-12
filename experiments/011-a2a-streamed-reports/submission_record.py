"""Keep the submitter's original A2A request and evidence together across restarts."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from a2a.types import a2a_pb2 as pb
from google.protobuf.message import DecodeError

from report_review import Receipt, receipt_amounts


@dataclass(frozen=True)
class Submission:
    claim_id: str
    payload: bytes
    receipts: tuple[Receipt, ...]


def manifest_digest(receipts: tuple[Receipt, ...]) -> str:
    """Bind receipt IDs to exact amounts, independently of receipt order."""
    canonical = json.dumps(sorted(receipt_amounts(receipts).items()), separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _request(
    claim_id: str, message_id: str, receipts: tuple[Receipt, ...]
) -> pb.SendMessageRequest:
    return pb.SendMessageRequest(
        metadata={"receipt_manifest_sha256": manifest_digest(receipts)},
        message=pb.Message(
            role=pb.Role.ROLE_USER,
            message_id=message_id,
            metadata={"claim_id": claim_id},
            parts=[pb.Part(text="Send the expense report.")],
        ),
    )


def _checksum(payload: bytes, manifest: bytes) -> bytes:
    return hashlib.sha256(len(payload).to_bytes(8, "big") + payload + manifest).digest()


def prepare_submission(path: Path, receipts: tuple[Receipt, ...]) -> Submission:
    """Persist one submission before sending. Never reuse an existing file."""
    receipts = tuple(receipts)
    manifest = json.dumps(list(receipt_amounts(receipts).items())).encode()
    claim_id = str(uuid4())
    payload = _request(claim_id, str(uuid4()), receipts).SerializeToString(deterministic=True)

    path.touch(exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN")
        db.execute("CREATE TABLE submission (payload BLOB, manifest BLOB, checksum BLOB)")
        db.execute(
            "INSERT INTO submission VALUES (?, ?, ?)",
            (payload, manifest, _checksum(payload, manifest)),
        )
    return Submission(claim_id, payload, receipts)


def load_submission(path: Path) -> Submission:
    """Read the original bytes without recreating missing or damaged evidence."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        (row,) = db.execute("SELECT payload, manifest, checksum FROM submission")
    payload, manifest, checksum = row
    if not all(isinstance(field, bytes) for field in row) or checksum != _checksum(
        payload, manifest
    ):
        raise ValueError("The saved request or receipt list is damaged.")
    try:
        request = pb.SendMessageRequest.FromString(payload)
        receipts = tuple(Receipt(*pair) for pair in json.loads(manifest))
    except (DecodeError, TypeError, ValueError) as error:
        raise ValueError("Invalid submission record.") from error
    receipt_amounts(receipts)
    message = request.message
    field = message.metadata.fields.get("claim_id")
    claim_id = field.string_value if field is not None else ""
    if (
        not claim_id.strip()
        or not message.message_id.strip()
        or request != _request(claim_id, message.message_id, receipts)
    ):
        raise ValueError("Expected a booking request with claim and message IDs.")
    return Submission(claim_id, payload, receipts)
