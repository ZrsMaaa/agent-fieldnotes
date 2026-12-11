"""Route review replies to two parallel LangGraph interrupts in a SQLite checkpoint."""

from collections.abc import Iterable, Mapping
from contextlib import closing, contextmanager
import json
import operator
from pathlib import Path
import sqlite3
import sys
from typing import Annotated, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from claimcheck import verify


FIXTURES = ROOT / "experiments" / "006-claim-check"
DRAFT_FILES = {"draft_a": "correct-year.json", "draft_b": "wrong-period.json"}


class ReviewState(TypedDict):
    drafts: dict[str, dict]
    outcomes: Annotated[list[dict], operator.add]


def _fixture(name):
    return json.loads((FIXTURES / name).read_bytes())


def reference_reply(request):
    """Build an addressed decision using the evidence for the annual sales question."""
    verdict = verify(_fixture("apple.json"), request["claim"], _fixture("annual-question.json"))
    decision = {"verified": "publish", "contradicted": "revise"}[verdict["status"]]
    return {"id": request["id"], "draft": request["draft"], "decision": decision}


def build_review_graph(checkpointer):
    def reviewer(draft):
        def review(state):
            reply = interrupt({"draft": draft, "claim": state["drafts"][draft]})
            if reply["draft"] != draft or reply["decision"] not in ("publish", "revise"):
                raise ValueError(f"Invalid decision for {draft}")
            return {"outcomes": [reply]}

        return review

    graph = StateGraph(ReviewState)
    for draft in DRAFT_FILES:
        graph.add_node(draft, reviewer(draft))
        graph.add_edge(START, draft)
        graph.add_edge(draft, END)
    return graph.compile(checkpointer=checkpointer)


@contextmanager
def _session(path, thread_id):
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise ValueError("A nonempty review thread ID is required")
    if not str(path) or str(path) == ":memory:":
        raise ValueError("Use a file-backed checkpoint database")
    path = Path(path).resolve()
    # Lock a separate file so the saver can commit its own checkpoints while the
    # reader, validation, and graph invocation share one cross-process lock.
    with closing(sqlite3.connect(str(path) + ".lock.sqlite", timeout=30)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        with SqliteSaver.from_conn_string(str(path)) as saver:
            yield build_review_graph(saver), {"configurable": {"thread_id": thread_id}}


def _snapshot(state):
    if state.created_at is None:
        raise ValueError("Unknown review thread")
    return {
        "pending": [{"id": item.id, **item.value} for item in state.interrupts],
        "outcomes": state.values["outcomes"],
    }


def start_reviews(path, thread_id):
    """Start or recover the review thread and return its durable approvals."""
    with _session(path, thread_id) as (graph, config):
        state = graph.get_state(config)
        if state.created_at is None:
            drafts = {name: _fixture(file) for name, file in DRAFT_FILES.items()}
            graph.invoke({"drafts": drafts, "outcomes": []}, config, durability="sync")
        elif len(state.next) > len(state.interrupts):
            # Each reviewer pauses once. A worker may exit after its task is
            # checkpointed but before the pending question is saved.
            graph.invoke(None, config, durability="sync")
        else:
            return _snapshot(state)
        return _snapshot(graph.get_state(config))


def read_reviews(path, thread_id):
    with _session(path, thread_id) as (graph, config):
        return _snapshot(graph.get_state(config))


def submit_decisions(path, thread_id, replies: Iterable[Mapping]):
    """Apply addressed replies as one batch and return the persisted review state."""
    with _session(path, thread_id) as (graph, config):
        current = _snapshot(graph.get_state(config))
        processed = {item["id"]: item for item in current["outcomes"]}
        pending = {item["id"]: item["draft"] for item in current["pending"]}
        new = {}
        for reply in replies:
            if not isinstance(reply, Mapping) or not isinstance(reply.get("id"), str):
                raise ValueError("A decision needs its interrupt ID")
            key = reply["id"]
            draft, decision = reply.get("draft"), reply.get("decision")
            if not isinstance(draft, str) or decision not in ("publish", "revise"):
                raise ValueError("A decision needs a draft and either publish or revise")
            receipt = {"id": key, "draft": draft, "decision": decision}
            previous = processed.get(key) or new.get(key)
            if previous is not None:
                if previous != receipt:
                    raise ValueError(f"Conflicting reply for interrupt {key}")
            elif pending.get(key) != draft:
                raise ValueError(f"No pending interrupt {key} for {draft}")
            else:
                new[key] = receipt
        if not new:
            return current
        graph.invoke(Command(resume=new), config, durability="sync")
        saved = _snapshot(graph.get_state(config))
        recorded = {item["id"]: item for item in saved["outcomes"]}
        if any(recorded.get(key) != receipt for key, receipt in new.items()):
            raise RuntimeError("LangGraph did not record all submitted decisions")
        return saved
