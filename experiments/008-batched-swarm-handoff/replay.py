"""Replay the same financial lookup and handoff with stock and batched routing."""

import json
from pathlib import Path

from langchain.agents import create_agent
from langchain.messages import AIMessage, ToolMessage
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langgraph_swarm import create_handoff_tool, create_swarm

from batched_handoff import BatchHandoff


APPLE = Path(__file__).resolve().parents[1] / "006-claim-check" / "apple.json"
CALLS = [
    {"id": "sales-lookup", "name": "lookup_sales", "args": {}},
    {"id": "handoff", "name": "request_review", "args": {}},
]


def read_sales():
    report = json.loads(APPLE.read_text(encoding="utf-8"))
    cell, = (item for item in report["cells"] if item["id"] == "net-sales-3")
    return {"cell": cell, "source_url": report["source_url"], "source_locator": report["source_locator"]}


class ScriptedReader(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self  # The offline model's tool-call batch is fixed.


class ReviewerInputs(BaseCallbackHandler):
    def __init__(self):
        self.requests = []

    def on_chat_model_start(self, serialized, messages, **kwargs):
        self.requests.extend(messages)


def replay(*, batched):
    executions = 0

    def lookup_sales() -> str:
        """Look up Apple's FY2024 net sales and the source cell."""
        nonlocal executions
        executions += 1
        return json.dumps(read_sales())

    reader = ScriptedReader(responses=[AIMessage(content="", tool_calls=CALLS), AIMessage(content="Done")])
    capture = ReviewerInputs()
    reviewer = FakeMessagesListChatModel(responses=[AIMessage(content="Done")], callbacks=[capture])
    tools = [lookup_sales]
    middleware = []
    if batched:
        middleware.append(BatchHandoff("Reader", {"request_review": "Reviewer"}))
    else:
        tools.append(create_handoff_tool(agent_name="Reviewer", name="request_review"))
    graph = create_swarm([
        create_agent(reader, name="Reader", tools=tools, middleware=middleware),
        create_agent(reviewer, name="Reviewer"),
    ], default_active_agent="Reader")
    if batched:
        middleware[0].add_routes(graph)
    graph.compile().invoke({"messages": [("user", "Look up Apple's FY2024 net sales and request a review.")]})

    received, = capture.requests
    requested = [call["id"] for msg in received if isinstance(msg, AIMessage) for call in msg.tool_calls]
    replies = [msg for msg in received if isinstance(msg, ToolMessage)]
    return {
        "lookup_executions": executions,
        "requested_ids": requested,
        "answered_ids": [msg.tool_call_id for msg in replies],
        "reviewer_evidence": [json.loads(msg.content) for msg in replies if msg.tool_call_id == "sales-lookup"],
    }


def main():
    stock = replay(batched=False)
    batched = replay(batched=True)
    print(json.dumps({"stock": stock, "batched": batched}, indent=2))
    expected_ids = [call["id"] for call in CALLS]
    return int(not (
        stock["lookup_executions"] == batched["lookup_executions"] == 1
        and stock["requested_ids"] == batched["requested_ids"] == expected_ids
        and stock["answered_ids"] == ["handoff"] and stock["reviewer_evidence"] == []
        and sorted(batched["answered_ids"]) == sorted(expected_ids)
        and batched["reviewer_evidence"] == [read_sales()]
    ))


if __name__ == "__main__":
    raise SystemExit(main())
