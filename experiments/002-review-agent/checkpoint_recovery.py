"""Crash and resume an approved Apple report across two independent SQLite commits."""

import argparse
from contextlib import closing, contextmanager
from importlib.metadata import version
import json
from multiprocessing import get_context
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from langgraph.checkpoint.sqlite import SqliteSaver

from checkpoint_handoff import ReportArchive, build_graph
from review_store import ReviewStore

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from claimcheck import verify


CONFIG = {"configurable": {"thread_id": "apple-annual-review"}}
CRASH_EXIT = 73
# Expected row count and archive acknowledgement after resuming each cut.
EXPECTED = {
    ("append_only", "apply_review"): (0, None),
    ("append_only", "archive_report"): (2, "inserted"),
    ("deduplicated", "apply_review"): (1, "inserted"),
    ("deduplicated", "archive_report"): (1, "existing"),
}


class AppendOnlyArchive:
    """Control sink: every call appends a report, including redeliveries."""

    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS reports (ticket TEXT NOT NULL)")

    def record(self, ticket):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO reports VALUES (?)", (json.dumps(ticket),))
        return "inserted"

    def tickets(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [json.loads(row[0]) for row in db.execute("SELECT ticket FROM reports ORDER BY rowid")]


def reviewed_apple(store):
    def load(name):
        return json.loads((ROOT / "experiments" / "006-claim-check" / name).read_bytes())

    target = load("annual-question.json")
    store.start("apple-annual", target)
    ticket = store.submit("apple-annual", 0, load("correct-year.json"))
    verdict = verify(load("apple.json"), ticket["candidate"], ticket["target"])
    if verdict["status"] != "verified":
        raise AssertionError(f"Expected the public annual claim to be verified: {verdict}")
    return {"ticket": ticket, "decision": "accept", "feedback": None}


@contextmanager
def open_graph(directory, policy, crash_after=None):
    store = ReviewStore(directory / "review.sqlite")
    archive = (ReportArchive if policy == "deduplicated" else AppendOnlyArchive)(directory / "archive.sqlite")

    def apply_review(ticket, decision, *, feedback=None):
        outcome = store.decide(ticket, decision, feedback=feedback)
        if crash_after == "apply_review":
            os._exit(CRASH_EXIT)  # Commit completed, node hasn't returned to LangGraph.
        return outcome

    def archive_report(ticket):
        outcome = archive.record(ticket)
        if crash_after == "archive_report":
            os._exit(CRASH_EXIT)
        return outcome

    with SqliteSaver.from_conn_string(str(directory / "workflow.sqlite")) as saver:
        graph = build_graph(saver, apply_review, archive_report, replay_approvals=(policy == "deduplicated"))
        yield graph, archive


def invoke(directory, policy, envelope, crash_after):
    with open_graph(directory, policy, crash_after) as (graph, _):
        graph_input = None if envelope is None else {"review": envelope}
        graph.invoke(graph_input, CONFIG, durability="sync")


def run_process(directory, policy, envelope, crash_after=None):
    process = get_context("spawn").Process(target=invoke, args=(directory, policy, envelope, crash_after))
    process.start()
    try:
        process.join(timeout=60)
        if process.is_alive():
            raise TimeoutError(f"{policy} worker timed out (crash_after={crash_after})")
        expected_exit = CRASH_EXIT if crash_after else 0
        if process.exitcode != expected_exit:
            raise RuntimeError(f"Worker exited with {process.exitcode}, expected {expected_exit}")
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=5)
        process.close()


def run_case(directory, policy, crash_after):
    store = ReviewStore(directory / "review.sqlite")
    envelope = reviewed_apple(store)
    ticket = envelope["ticket"]
    published = {"task_id": ticket["task_id"], "revision": ticket["revision"],
                 "status": "published", "published": ticket["candidate"]}

    run_process(directory, policy, envelope, crash_after)
    with open_graph(directory, policy) as (graph, archive):
        interrupted = graph.get_state(CONFIG)
        before = archive.tickets()
    if interrupted.next != (crash_after,) or interrupted.values["review"] != envelope:
        raise AssertionError(f"Unexpected checkpoint after {crash_after}: {interrupted}")
    if store.result(ticket["task_id"]) != published or before != ([ticket] if crash_after == "archive_report" else []):
        raise AssertionError(f"Unexpected committed data after {crash_after}")

    # Resume from the thread's checkpoint; the replacement process receives no envelope.
    run_process(directory, policy, None)
    with open_graph(directory, policy) as (graph, archive):
        finished = graph.get_state(CONFIG)
        after = archive.tickets()
    expected_count, expected_archive = EXPECTED[policy, crash_after]
    expected_review = "published" if crash_after == "archive_report" else "duplicate"
    final_review = finished.values["review_outcome"]
    final_archive = finished.values["archive_outcome"]
    if finished.next or (final_review, final_archive) != (expected_review, expected_archive):
        raise AssertionError(f"Unexpected final workflow state: {finished}")
    if store.result(ticket["task_id"]) != published or after != [ticket] * expected_count:
        raise AssertionError(f"Expected {expected_count} exact archived tickets, got {after}")
    return {"policy": policy, "crashed_node": crash_after, "next_after_crash": list(interrupted.next),
            "ticket_digest": ticket["digest"], "review_outcome": final_review, "archive_outcome": final_archive,
            "archive_rows_before_resume": len(before), "archive_rows_after_resume": len(after)}


def run_trials():
    cases = []
    for policy, node in EXPECTED:
        with TemporaryDirectory() as directory:
            cases.append(run_case(Path(directory), policy, node))
    return {"langgraph": version("langgraph"), "sqlite_saver": version("langgraph-checkpoint-sqlite"),
            "cases": cases}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Include checkpoint and node outcomes")
    args = parser.parse_args()
    report = run_trials()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for row in report["cases"]:
            print(f"{row['policy']:13} crash after {row['crashed_node']:14} "
                  f"archive rows {row['archive_rows_before_resume']} -> {row['archive_rows_after_resume']}")
