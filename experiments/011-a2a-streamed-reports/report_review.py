"""Review a streamed expense report through two independent A2A gRPC clients."""

import asyncio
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


EXPENSE_CENTS = (1000, 2000, 2000, 500)
LIMITS_CENTS = (5000, 5800)
REPORT_ID = "expenses"
RPC_METADATA = (("a2a-version", "1.0"),)
RPC_TIMEOUT = 10


@dataclass(frozen=True)
class Review:
    total_cents: int | None
    decision: str


def _part_cents(artifact: pb.Artifact) -> list[int]:
    rows = []
    for part in artifact.parts:
        if not (part.text.isascii() and part.text.isdecimal()):
            raise ValueError(
                "Each expense must be a text part containing ASCII digits."
            )
        rows.append(int(part.text))
    return rows


def _report_cents(task: pb.Task) -> list[int]:
    reports = [
        artifact for artifact in task.artifacts if artifact.artifact_id == REPORT_ID
    ]
    if len(reports) != 1 or not reports[0].parts:
        raise ValueError("Expected one nonempty expenses artifact.")
    return _part_cents(reports[0])


def _completed_report_cents(task: pb.Task, expected_task_id: str) -> list[int]:
    if not expected_task_id or task.id != expected_task_id:
        raise ValueError("The returned task ID differs from the requested task ID.")
    if task.status.state != pb.TaskState.TASK_STATE_COMPLETED:
        raise ValueError("The expense task has not completed.")
    rows = _report_cents(task)
    if len(rows) != len(EXPENSE_CENTS):
        raise ValueError(f"Expected {len(EXPENSE_CENTS)} expense rows in the completed report.")
    return rows


def _decision(total_cents: int, limit_cents: int) -> str:
    return "over_limit" if total_cents > limit_cents else "within_limit"


def review_task(task: pb.Task, *, expected_task_id: str, limit_cents: int) -> Review:
    """Decide from the completed GetTask response. Keep equal-valued expense rows."""
    try:
        total = sum(_completed_report_cents(task, expected_task_id))
    except ValueError:
        return Review(None, "unavailable")
    return Review(total, _decision(total, limit_cents))


class ExpenseAgent(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        for index, amount in enumerate(EXPENSE_CENTS):
            await updater.add_artifact(
                [pb.Part(text=str(amount))],
                artifact_id=REPORT_ID,
                append=index > 0,
                last_chunk=index == len(EXPENSE_CENTS) - 1,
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


async def _serve(resources: AsyncExitStack, observer: PauseAfterWrite) -> str:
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
        agent_executor=ExpenseAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
        plugins=plugins.sequential(observer),
    )
    resources.push_async_callback(handler.aclose)
    resources.push_async_callback(server.stop, 0)
    rpc.add_A2AServiceServicer_to_server(GrpcHandler(handler), server)
    await server.start()
    return address


async def run_trial(after_part: int) -> dict:
    if type(after_part) is not int or not 1 <= after_part <= len(EXPENSE_CENTS):
        raise ValueError(
            f"after_part must be an integer from 1 to {len(EXPENSE_CENTS)}."
        )

    observer = PauseAfterWrite(after_part)
    async with AsyncExitStack() as resources:
        address = await _serve(resources, observer)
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
        snapshot = _report_cents(first.task)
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
        stored_rows = _completed_report_cents(stored, task_id)
        sender_rows = _completed_report_cents((await send).task, task_id)
        if sender_rows != stored_rows or stored_rows != list(EXPENSE_CENTS):
            raise RuntimeError(
                f"The fixed report differed: SendMessage={sender_rows}, GetTask={stored_rows}"
            )

    unique = list(dict.fromkeys(streamed))
    totals = {
        "stream": sum(streamed),
        "unique": sum(unique),
        "verified": sum(stored_rows),
    }
    reviews = {
        str(limit): {
            "stream": _decision(totals["stream"], limit),
            "unique": _decision(totals["unique"], limit),
            "verified": review_task(
                stored, expected_task_id=task_id, limit_cents=limit
            ).decision,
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
        "totals_cents": totals,
        "reviews": reviews,
    }


async def main() -> None:
    trials = [
        await run_trial(boundary) for boundary in range(1, len(EXPENSE_CENTS) + 1)
    ]
    print(json.dumps({"sdk_version": version("a2a-sdk"), "trials": trials}, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
