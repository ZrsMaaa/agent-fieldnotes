"""Review a streamed expense report through two independent A2A gRPC clients."""

import asyncio
from collections.abc import Iterable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from importlib.metadata import version
import json

import grpc
from a2a import plugins
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.plugins import TaskEventInfo, TaskObserverPlugin
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler, GrpcHandler
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import a2a_pb2 as pb, a2a_pb2_grpc as rpc


LIMITS_CENTS = (5000, 5800)
REPORT_ID = "expenses"
RPC_METADATA = (("a2a-version", "1.0"),)
RPC_TIMEOUT = 10


@dataclass(frozen=True)
class Receipt:
    receipt_id: str
    cents: int


SOURCE_RECEIPTS = (
    Receipt("rail-104", 1000),
    Receipt("meal-17", 2000),
    Receipt("meal-19", 2000),
    Receipt("parking-4", 500),
)
EXPENSE_CENTS = tuple(receipt.cents for receipt in SOURCE_RECEIPTS)


@dataclass(frozen=True)
class Review:
    total_cents: int | None
    decision: str
    reason: str | None = None


def _part_cents(artifact: pb.Artifact) -> list[int]:
    rows = []
    for part in artifact.parts:
        if not (part.text.isascii() and part.text.isdecimal()):
            raise ValueError(
                "Each expense must be a text part containing ASCII digits."
            )
        rows.append(int(part.text))
    return rows


def _expense_artifact(task: pb.Task) -> pb.Artifact:
    reports = [
        artifact for artifact in task.artifacts if artifact.artifact_id == REPORT_ID
    ]
    if len(reports) != 1 or not reports[0].parts:
        raise ValueError("Expected one nonempty expenses artifact.")
    return reports[0]


def _completed_report(task: pb.Task, expected_task_id: str) -> pb.Artifact:
    if not expected_task_id or task.id != expected_task_id:
        raise ValueError("The returned task ID differs from the requested task ID.")
    if task.status.state != pb.TaskState.TASK_STATE_COMPLETED:
        raise ValueError("The expense task has not completed.")
    return _expense_artifact(task)


def _decision(total_cents: int | None, limit_cents: int) -> str:
    if total_cents is None:
        return "unavailable"
    return "over_limit" if total_cents > limit_cents else "within_limit"


def _receipt_id(part: pb.Part) -> str:
    value = part.metadata.fields.get("receipt_id")
    return value.string_value if value is not None else ""


def receipt_amounts(receipts: Iterable[Receipt]) -> dict[str, int]:
    """Index a nonempty manifest by its unique receipt IDs."""
    amounts = {}
    for receipt in receipts:
        key = getattr(receipt, "receipt_id", None)
        if not isinstance(key, str) or not key.strip() or key in amounts:
            raise ValueError("The source must have a unique, nonempty ID for each receipt.")
        cents = getattr(receipt, "cents", None)
        if type(cents) is not int or cents < 0:
            raise ValueError(f"Invalid source amount for receipt {key!r}.")
        amounts[key] = cents
    if not amounts:
        raise ValueError("The source contains no receipts.")
    return amounts


def _match_receipts(
    report: pb.Artifact, rows: list[int], source_receipts: tuple[Receipt, ...]
) -> None:
    remaining = receipt_amounts(source_receipts)
    for part, amount in zip(report.parts, rows, strict=True):
        key = _receipt_id(part)
        if not key:
            raise ValueError("An expense row is missing its receipt ID.")
        expected = remaining.pop(key, None)
        if expected is None:
            raise ValueError(f"Repeated or unexpected receipt {key!r}.")
        if amount != expected:
            raise ValueError(f"Receipt {key!r} reports {amount} cents, expected {expected}.")
    if remaining:
        raise ValueError(f"Missing source receipts: {', '.join(sorted(remaining))}.")


def review_task(
    task: pb.Task,
    *,
    expected_task_id: str,
    limit_cents: int,
    source_receipts: tuple[Receipt, ...] | None = None,
) -> Review:
    """Check the submitter's receipts, or the row count for an older amount-only task."""
    try:
        report = _completed_report(task, expected_task_id)
        rows = _part_cents(report)
        if source_receipts is None:
            if any("receipt_id" in part.metadata.fields for part in report.parts):
                raise ValueError("The source receipts are required for this report.")
            if len(rows) != len(EXPENSE_CENTS):
                raise ValueError(f"Expected {len(EXPENSE_CENTS)} expense rows.")
        else:
            _match_receipts(report, rows, source_receipts)
    except ValueError as error:
        return Review(None, "unavailable", str(error))
    total = sum(rows)
    return Review(total, _decision(total, limit_cents))


class ExpenseAgent(AgentExecutor):
    def __init__(self, receipts: tuple[Receipt, ...]) -> None:
        self.receipts = receipts

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        for index, receipt in enumerate(self.receipts):
            await updater.add_artifact(
                [pb.Part(text=str(receipt.cents), metadata={"receipt_id": receipt.receipt_id})],
                artifact_id=REPORT_ID,
                append=index > 0,
                last_chunk=index == len(self.receipts) - 1,
            )
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


class PauseAfterWrite(TaskObserverPlugin):
    """Hold one persisted artifact update before the SDK notifies subscribers."""

    def __init__(self, after_part: int) -> None:
        self.after_part = after_part
        self.parts_written = 0
        self.task_id = ""
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()

    async def on_task_event(self, info: TaskEventInfo) -> None:
        event = info.event
        if (
            isinstance(event, pb.TaskArtifactUpdateEvent)
            and event.artifact.artifact_id == REPORT_ID
        ):
            self.parts_written += 1
            if self.parts_written == self.after_part:
                self.task_id = info.task_id
                self.paused.set()
                await self.resume.wait()


async def serve_expenses(
    resources: AsyncExitStack, receipts: tuple[Receipt, ...], *observers: TaskObserverPlugin
) -> str:
    server = grpc.aio.server()
    port = server.add_insecure_port("127.0.0.1:0")
    address = f"127.0.0.1:{port}"
    card = pb.AgentCard(
        name="Expense reporter",
        version="1",
        description="Streams one expense per artifact update.",
        capabilities=pb.AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            pb.AgentSkill(
                id="expenses",
                name="Expenses",
                description="Send the expense report.",
                tags=["expenses"],
            )
        ],
        supported_interfaces=[
            pb.AgentInterface(
                url=address,
                protocol_binding="GRPC",
                protocol_version="1.0",
            )
        ],
    )
    handler = DefaultRequestHandler(
        agent_executor=ExpenseAgent(receipts),
        task_store=InMemoryTaskStore(),
        agent_card=card,
        plugins=plugins.sequential(*observers),
    )
    resources.push_async_callback(handler.aclose)
    resources.push_async_callback(server.stop, 0)
    rpc.add_A2AServiceServicer_to_server(GrpcHandler(handler), server)
    await server.start()
    return address


async def run_trial(
    after_part: int, *, reported_receipts: tuple[Receipt, ...] = SOURCE_RECEIPTS
) -> dict:
    if type(after_part) is not int or not 1 <= after_part <= len(reported_receipts):
        raise ValueError(
            f"after_part must be an integer from 1 to {len(reported_receipts)}."
        )

    observer = PauseAfterWrite(after_part)
    async with AsyncExitStack() as resources:
        address = await serve_expenses(resources, reported_receipts, observer)
        sender_channel = await resources.enter_async_context(
            grpc.aio.insecure_channel(address)
        )
        reviewer_channel = await resources.enter_async_context(
            grpc.aio.insecure_channel(address)
        )
        sender = rpc.A2AServiceStub(sender_channel)
        reviewer = rpc.A2AServiceStub(reviewer_channel)
        send = sender.SendMessage(
            pb.SendMessageRequest(
                message=pb.Message(
                    message_id="request-expenses",
                    role=pb.Role.ROLE_USER,
                    parts=[pb.Part(text="Send the expense report.")],
                )
            ),
            metadata=RPC_METADATA,
            timeout=RPC_TIMEOUT,
        )
        resources.callback(send.cancel)
        resources.callback(observer.resume.set)
        await asyncio.wait_for(observer.paused.wait(), timeout=5)

        task_id = observer.task_id
        subscription = reviewer.SubscribeToTask(
            pb.SubscribeToTaskRequest(id=task_id),
            metadata=RPC_METADATA,
            timeout=RPC_TIMEOUT,
        )
        resources.callback(subscription.cancel)
        first = await subscription.read()
        if (
            first is grpc.aio.EOF
            or not first.HasField("task")
            or first.task.id != task_id
        ):
            raise RuntimeError(
                "Expected the requested task snapshot at the start of SubscribeToTask."
            )
        snapshot = _part_cents(_expense_artifact(first.task))
        streamed = snapshot.copy()
        updates = []
        observer.resume.set()
        while True:
            response = await subscription.read()
            if response is grpc.aio.EOF:
                break
            if not response.HasField("artifact_update"):
                continue
            event = response.artifact_update
            if event.task_id != task_id or event.artifact.artifact_id != REPORT_ID:
                continue
            rows = _part_cents(event.artifact)
            updates.append({"append": event.append, "cents": rows})
            if not event.append:
                streamed.clear()
            streamed.extend(rows)

        stored = await reviewer.GetTask(
            pb.GetTaskRequest(id=task_id),
            metadata=RPC_METADATA,
            timeout=RPC_TIMEOUT,
        )
        stored_report = _completed_report(stored, task_id)
        sender_report = _completed_report((await send).task, task_id)
        stored_rows = _part_cents(stored_report)
        sender_rows = _part_cents(sender_report)
        if sender_report != stored_report or stored_rows != [r.cents for r in reported_receipts]:
            raise RuntimeError(
                f"Report delivery differed: SendMessage={sender_rows}, GetTask={stored_rows}"
            )

    unique = list(dict.fromkeys(streamed))
    verified = {
        limit: review_task(
            stored, expected_task_id=task_id, limit_cents=limit, source_receipts=SOURCE_RECEIPTS
        )
        for limit in LIMITS_CENTS
    }
    first_review = verified[LIMITS_CENTS[0]]
    totals = {
        "stream": sum(streamed),
        "unique": sum(unique),
        "count_only": sum(stored_rows) if len(stored_rows) == len(SOURCE_RECEIPTS) else None,
        "verified": first_review.total_cents,
    }
    reviews = {
        str(limit): {
            "stream": _decision(totals["stream"], limit),
            "unique": _decision(totals["unique"], limit),
            "count_only": _decision(totals["count_only"], limit),
            "verified": verified[limit].decision,
        }
        for limit in LIMITS_CENTS
    }
    return {
        "after_part": after_part,
        "snapshot_cents": snapshot,
        "updates": updates,
        "streamed_cents": streamed,
        "unique_cents": unique,
        "sender_cents": sender_rows,
        "stored_cents": stored_rows,
        "stored_receipt_ids": [_receipt_id(part) for part in stored_report.parts],
        "verification_error": first_review.reason,
        "totals_cents": totals,
        "reviews": reviews,
    }


async def main() -> None:
    trials = [
        await run_trial(boundary) for boundary in range(1, len(EXPENSE_CENTS) + 1)
    ]
    rail, first_meal, second_meal, parking = SOURCE_RECEIPTS
    substitutions = {}
    for name, reported in {
        "repeat_cheaper": (rail, first_meal, parking, parking),
        "repeat_same_amount": (rail, first_meal, first_meal, parking),
        "swap_amounts": (
            Receipt(rail.receipt_id, parking.cents), first_meal, second_meal,
            Receipt(parking.receipt_id, rail.cents),
        ),
    }.items():
        trial = await run_trial(2, reported_receipts=reported)
        substitutions[name] = {
            key: trial[key] for key in (
                "stored_receipt_ids", "stored_cents", "totals_cents", "reviews", "verification_error"
            )
        }
    print(json.dumps({
        "sdk_version": version("a2a-sdk"), "trials": trials, "substitutions": substitutions
    }, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
