"""Replay reversed replies to two simultaneous financial review requests."""

import argparse
from importlib.metadata import version
import json
from multiprocessing import get_context
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from parallel_reviews import build_review_graph, read_reviews, reference_reply, start_reviews, submit_decisions


THREAD = "apple-annual-reviews"
EXPECTED = {"draft_a": "publish", "draft_b": "revise"}


def pause(directory):
    state = start_reviews(directory / "reviews.sqlite", THREAD)
    requests = state["pending"]
    replies = [reference_reply(request) for request in reversed(requests)]
    if (len(requests) != 2 or len({r["id"] for r in requests}) != 2 or state["outcomes"]
            or {r["draft"]: r["decision"] for r in replies} != EXPECTED):
        raise AssertionError(f"Expected two distinct interruptions and opposite ClaimCheck decisions: {state}")
    (directory / "replies.json").write_text(json.dumps(replies), encoding="utf-8")
    return {"pid": os.getpid(), "requests": requests, "replies": replies}


def resume(directory, mode):
    path = directory / "reviews.sqlite"
    requests = read_reviews(path, THREAD)["pending"]
    replies = json.loads((directory / "replies.json").read_bytes())
    error = None
    if mode == "keyed":
        submit_decisions(path, THREAD, replies)
    else:
        # Two application controls against the same graph, bypassing the router.
        if mode == "unkeyed":
            payload = replies
        else:
            # A dispatcher strips the original address and pairs by arrival order.
            payload = {r["id"]: {"id": r["id"], "draft": r["draft"], "decision": reply["decision"]}
                       for r, reply in zip(requests, replies, strict=True)}
        with SqliteSaver.from_conn_string(str(path)) as saver:
            graph = build_review_graph(saver)
            try:
                graph.invoke(Command(resume=payload), {"configurable": {"thread_id": THREAD}}, durability="sync")
            except RuntimeError as exc:
                if mode != "unkeyed" or "multiple pending interrupts" not in str(exc):
                    raise
                error = str(exc)
    return {"pid": os.getpid(), "before": requests, "after": read_reviews(path, THREAD), "error": error}


def in_fresh_process(phase, *args):
    with get_context("spawn").Pool(1) as worker:
        result = worker.apply_async(phase, args).get(timeout=120)
        worker.close()
        worker.join()
    return result


def run_case(mode):
    with TemporaryDirectory() as tmp:
        paused = in_fresh_process(pause, Path(tmp))
        resumed = in_fresh_process(resume, Path(tmp), mode)
    before, after = resumed["before"], resumed["after"]
    pending_by_id = {r["id"]: r for r in before}
    if len(before) != 2 or pending_by_id != {r["id"]: r for r in paused["requests"]}:
        raise AssertionError(f"{mode}: persisted requests changed across restart")
    if mode == "unkeyed":
        remaining = after["pending"]
        if (not resumed["error"] or after["outcomes"] or len(remaining) != 2
                or {r["id"]: r for r in remaining} != pending_by_id):
            raise AssertionError(f"Expected rejection with both drafts still pending: {resumed}")
    else:
        expected = EXPECTED if mode == "keyed" else {"draft_a": "revise", "draft_b": "publish"}
        outcomes = after["outcomes"]
        expected_addresses = {(r["id"], r["draft"], expected[r["draft"]]) for r in before}
        actual = {(r["id"], r["draft"], r["decision"]) for r in outcomes}
        if after["pending"] or len(outcomes) != 2 or actual != expected_addresses:
            raise AssertionError(f"{mode}: unexpected persisted review decisions: {after}")
    return {"case": mode, "pause_pid": paused["pid"], "resume_pid": resumed["pid"],
            "requests": before, "replies_in_arrival_order": paused["replies"], **after, "error": resumed["error"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Include requests, reply IDs and checkpoint outcomes")
    args = parser.parse_args()
    cases = [run_case(mode) for mode in ("unkeyed", "positional", "keyed")]
    if args.json:
        packages = ("langgraph", "langgraph-checkpoint", "langgraph-checkpoint-sqlite")
        print(json.dumps({"versions": {p: version(p) for p in packages}, "cases": cases}, indent=2))
    else:
        claims = {r["draft"]: r["claim"]["amount"] for r in cases[0]["requests"]}
        print(f"Apple FY2024 net sales: draft_a cites annual sales of ${claims['draft_a']}B; "
              f"draft_b cites a quarter's ${claims['draft_b']}B.")
        print("Checkpoint decisions after reversed replies:")
        for case in cases:
            outcomes = ", ".join(f"{r['draft']}={r['decision']}" for r in case["outcomes"])
            print(f"{case['case']:10} {outcomes or 'rejected'}; pending={len(case['pending'])}")
