import asyncio
import tempfile
import unittest
from pathlib import Path
from threading import Event
from typing import Annotated

from langchain.agents import create_agent
from langchain.messages import AIMessage, ToolMessage
from langchain.tools import InjectedToolCallId, tool
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command, interrupt
from langgraph_swarm import create_handoff_tool, create_swarm
from pydantic import Field, PrivateAttr

from batched_handoff import AmbiguousHandoff, BatchHandoff


QUESTION = {"messages": [("user", "Check the report period.")]}
CONFIG = {"configurable": {"thread_id": "financial-review"}}
ROUTES = {"request_review": "Reviewer", "request_audit": "Auditor"}


class ScriptedModel(BaseChatModel):
    requested_tools: list[str] = Field(default_factory=list)
    id_prefix: str = "call"
    _requests: list = PrivateAttr(default_factory=list)

    @property
    def _llm_type(self):
        return "scripted-tool-batch"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        first_request = not self._requests
        self._requests.append(list(messages))
        batch = self.requested_tools if first_request else []
        calls = [
            {"name": name, "id": f"{self.id_prefix}-{index}", "args": {}}
            for index, name in enumerate(batch)
        ]
        answer = AIMessage(content="" if calls else "Done.", tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=answer)])


def make_swarm(batch, *, stock=False, saver=None, gated=False, direct=False):
    reads = []

    @tool(return_direct=direct)
    def lookup() -> str:
        """Read the report period."""
        period = interrupt("Which period?") if gated else "FY2024"
        reads.append(period)
        return period

    sender = ScriptedModel(requested_tools=batch)
    tools = [lookup]
    middleware = []
    if stock:
        tools += [create_handoff_tool(agent_name=dest, name=name) for name, dest in ROUTES.items()]
    else:
        middleware.append(BatchHandoff("Reader", ROUTES))
    reader = create_agent(sender, name="Reader", tools=tools, middleware=middleware)
    recipients = {name: ScriptedModel() for name in ROUTES.values()}
    agents = [reader, *(create_agent(model, name=name) for name, model in recipients.items())]
    builder = create_swarm(agents, default_active_agent="Reader")
    for handoff in middleware:
        handoff.add_routes(builder)
    return builder.compile(checkpointer=saver), sender, recipients, reads


def invoke(app, async_mode):
    if async_mode:
        return asyncio.run(app.ainvoke(QUESTION, CONFIG))
    return app.invoke(QUESTION, CONFIG)


class BatchedHandoffTests(unittest.TestCase):
    def assert_receipt(self, messages, names, period="FY2024"):
        requested = [
            (call["id"], call["name"])
            for msg in messages if isinstance(msg, AIMessage)
            for call in msg.tool_calls
        ]
        expected = [(f"call-{index}", name) for index, name in enumerate(names)]
        self.assertEqual(requested, expected)
        replies = [msg for msg in messages if isinstance(msg, ToolMessage)]
        self.assertCountEqual([(msg.tool_call_id, msg.name) for msg in replies], expected)
        for reply in replies:
            self.assertEqual(reply.status, "success")
            if reply.name == "lookup":
                self.assertEqual(reply.content, period)
            else:
                self.assertTrue(reply.content)

    def test_stock_recipient_misses_completed_lookup(self):
        # Control for the released dependency versions in requirements.txt.
        batch = ["lookup", "request_review"]
        app, _, recipients, reads = make_swarm(batch, stock=True)
        app.invoke(QUESTION)
        received, = recipients["Reviewer"]._requests
        requested = [call["id"] for msg in received if isinstance(msg, AIMessage) for call in msg.tool_calls]
        answered = [msg.tool_call_id for msg in received if isinstance(msg, ToolMessage)]
        self.assertEqual(reads, ["FY2024"])
        self.assertEqual(requested, ["call-0", "call-1"])
        self.assertEqual(answered, ["call-1"])

    def test_recipient_sees_complete_batch_and_owns_next_turn(self):
        batches = [
            ["lookup", "request_review"],
            ["request_review", "lookup"],
            ["lookup", "request_audit", "lookup"],
            ["request_audit"],
        ]
        for batch in batches:
            destination = next(ROUTES[name] for name in batch if name in ROUTES)
            for async_mode in (False, True):
                with self.subTest(batch=batch, async_mode=async_mode):
                    app, sender, recipients, reads = make_swarm(batch, saver=InMemorySaver())
                    result = invoke(app, async_mode)
                    self.assertEqual(result["active_agent"], destination)
                    received, = recipients[destination]._requests
                    self.assert_receipt(received, batch)
                    invoke(app, async_mode)
                    self.assertEqual(len(recipients[destination]._requests), 2)
                    for name, model in recipients.items():
                        if name != destination:
                            self.assertEqual(model._requests, [])
                    self.assertEqual(len(sender._requests), 1)
                    self.assertEqual(reads, ["FY2024"] * batch.count("lookup"))

    def test_local_batch_returns_to_its_own_model(self):
        batch = ["lookup", "lookup"]
        app, sender, recipients, reads = make_swarm(batch)
        app.invoke(QUESTION)
        self.assertEqual(len(sender._requests), 2)
        self.assert_receipt(sender._requests[-1], batch)
        self.assertTrue(all(not model._requests for model in recipients.values()))
        self.assertEqual(reads, ["FY2024", "FY2024"])

    def test_return_direct_lookup_alongside_handoff(self):
        batch = ["request_review", "lookup"]
        app, sender, recipients, reads = make_swarm(batch, direct=True)
        app.invoke(QUESTION)
        self.assertEqual(len(sender._requests), 1)
        received, = recipients["Reviewer"]._requests
        self.assert_receipt(received, batch)
        self.assertEqual(reads, ["FY2024"])

    def test_reviewer_can_return_the_conversation_to_the_reader(self):
        reader = ScriptedModel(requested_tools=["request_review"])
        reviewer = ScriptedModel(requested_tools=["return_to_reader"], id_prefix="review")
        outbound = BatchHandoff("Reader", {"request_review": "Reviewer"})
        inbound = BatchHandoff("Reviewer", {"return_to_reader": "Reader"})
        builder = create_swarm([
            create_agent(reader, name="Reader", middleware=[outbound]),
            create_agent(reviewer, name="Reviewer", middleware=[inbound]),
        ], default_active_agent="Reader")
        outbound.add_routes(builder)
        inbound.add_routes(builder)
        final = builder.compile().invoke(QUESTION)
        self.assertEqual(final["active_agent"], "Reader")
        self.assertEqual(len(reviewer._requests), 1)
        self.assertEqual(len(reader._requests), 2)
        replies = [msg for msg in reader._requests[-1] if isinstance(msg, ToolMessage)]
        self.assertEqual([(msg.tool_call_id, msg.name) for msg in replies],
                         [("call-0", "request_review"), ("review-0", "return_to_reader")])

    def test_ambiguous_batch_is_rejected_before_lookup_runs(self):
        for other in ("request_review", "request_audit"):
            for async_mode in (False, True):
                with self.subTest(other=other, async_mode=async_mode):
                    app, _, recipients, reads = make_swarm(["lookup", "request_review", other])
                    with self.assertRaises(AmbiguousHandoff):
                        invoke(app, async_mode)
                    self.assertEqual(reads, [])
                    self.assertTrue(all(not model._requests for model in recipients.values()))

    def test_reopen_sqlite_and_resume_original_tool_call(self):
        for batch in (["lookup", "request_review"], ["request_review", "lookup"]):
            with self.subTest(batch=batch), tempfile.TemporaryDirectory() as root:
                db = str(Path(root) / "swarm.sqlite")
                with SqliteSaver.from_conn_string(db) as saver:
                    app, _, recipients, reads = make_swarm(batch, saver=saver, gated=True)
                    stopped = app.invoke(QUESTION, CONFIG, durability="sync")
                    pending, = stopped["__interrupt__"]
                    self.assertEqual(recipients["Reviewer"]._requests, [])
                    self.assertEqual(reads, [])
                with SqliteSaver.from_conn_string(db) as saver:
                    new_app, sender, recipients, reads = make_swarm([], saver=saver, gated=True)
                    new_app.invoke(Command(resume={pending.id: "FY2025"}), CONFIG, durability="sync")
                    self.assertEqual(sender._requests, [])
                    received, = recipients["Reviewer"]._requests
                    self.assert_receipt(received, batch, "FY2025")
                    self.assertEqual(reads, ["FY2025"])

    def test_sibling_interrupt_reenters_lookup_but_delivers_one_result_on_pinned_versions(self):
        read_finished = Event()
        read_ids = []

        @tool(return_direct=True, response_format="content_and_artifact")
        def lookup(call_id: Annotated[str, InjectedToolCallId]) -> tuple[str, dict]:
            """Read the annual report and return the source cell."""
            read_ids.append(call_id)
            read_finished.set()
            return "FY2024", {"cell": "annual-net-sales"}

        @tool
        def approve() -> str:
            """Ask for approval once the report has been read."""
            if not read_finished.wait(timeout=5):
                raise TimeoutError("lookup did not finish before the approval")
            return interrupt("Approve the report period?")

        batch = ["lookup", "request_review", "approve"]
        reader = ScriptedModel(requested_tools=batch)
        reviewer = ScriptedModel()
        handoff = BatchHandoff("Reader", {"request_review": "Reviewer"})
        agents = [
            create_agent(reader, tools=[lookup, approve], middleware=[handoff], name="Reader"),
            create_agent(reviewer, name="Reviewer"),
        ]
        builder = create_swarm(agents, default_active_agent="Reader")
        handoff.add_routes(builder)
        app = builder.compile(checkpointer=InMemorySaver())
        stopped = app.invoke(QUESTION, CONFIG, durability="sync")
        pending, = stopped["__interrupt__"]
        self.assertEqual(read_ids, ["call-0"])
        self.assertEqual(reviewer._requests, [])
        app.invoke(Command(resume={pending.id: "approved"}), CONFIG, durability="sync")
        self.assertEqual(read_ids, ["call-0", "call-0"])
        received, = reviewer._requests
        self.assert_receipt(received, batch)
        replies = {msg.name: msg for msg in received if isinstance(msg, ToolMessage)}
        self.assertEqual(replies["lookup"].artifact, {"cell": "annual-net-sales"})
        self.assertEqual(replies["approve"].content, "approved")


if __name__ == "__main__":
    unittest.main()
