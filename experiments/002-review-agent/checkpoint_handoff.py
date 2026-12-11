"""Deliver one checkpointed review to a ReviewStore and an independent report archive."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from typing import Literal, NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph

from review_store import _json


class Review(TypedDict):
    ticket: dict
    decision: Literal["accept", "revise"]
    feedback: NotRequired[object]


class ReviewInput(TypedDict):
    review: Review


class DeliveryState(ReviewInput, total=False):
    review_outcome: str
    archive_outcome: str | None


def build_graph(checkpointer, apply_review, archive_report, *, replay_approvals=True):
    """Apply an exact review envelope before delivering its accepted ticket.

    Invoke with {"review": {"ticket": ..., "decision": ..., "feedback": ...}},
    a stable thread_id and durability="sync". Resume a stopped invocation with
    None and the same thread_id. The review travels in one checkpoint channel
    so a later envelope can omit feedback without inheriting a previous value.

    replay_approvals=False is the first-publication-only experimental control.
    The default retries downstream delivery after a duplicate approval.
    """
    def apply(state):
        review = state["review"]
        outcome = apply_review(review["ticket"], review["decision"], feedback=review.get("feedback"))
        return {"review_outcome": outcome, "archive_outcome": None}

    def destination(state):
        if state["review"]["decision"] == "accept":
            if state["review_outcome"] == "published" or (replay_approvals and state["review_outcome"] == "duplicate"):
                return "archive_report"
        return END

    def archive(state):
        return {"archive_outcome": archive_report(state["review"]["ticket"])}

    graph = StateGraph(DeliveryState, input_schema=ReviewInput)
    graph.add_node("apply_review", apply)
    graph.add_node("archive_report", archive)
    graph.add_edge(START, "apply_review")
    graph.add_conditional_edges("apply_review", destination, ["archive_report", END])
    graph.add_edge("archive_report", END)
    return graph.compile(checkpointer=checkpointer)


class ReportArchive:
    """Store accepted tickets from one source ReviewStore in a separate SQLite file."""

    def __init__(self, path):
        if not str(path) or str(path) == ":memory:":
            raise ValueError("Use a file-backed archive")
        self.path = Path(path).resolve()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS reports (
                task_id TEXT NOT NULL, revision INTEGER NOT NULL, ticket TEXT NOT NULL,
                PRIMARY KEY (task_id, revision)
            )""")

    def record(self, ticket):
        """Return inserted or existing. Reject a different payload under an existing key."""
        encoded = _json(ticket)
        key = (ticket["task_id"], ticket["revision"])
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            inserted = db.execute("""INSERT INTO reports (task_id, revision, ticket) VALUES (?, ?, ?)
                ON CONFLICT (task_id, revision) DO NOTHING""", (*key, encoded))
            if inserted.rowcount:
                return "inserted"
            saved, = db.execute("SELECT ticket FROM reports WHERE task_id = ? AND revision = ?", key).fetchone()
            if saved != encoded:
                raise ValueError("A different ticket already occupies this report revision")
            return "existing"

    def tickets(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [json.loads(ticket) for ticket, in db.execute("SELECT ticket FROM reports ORDER BY task_id, revision")]
