"""Race independent researchers and reviewers over twelve synthetic filings, offline."""

from collections import Counter
import json
import multiprocessing
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from review_store import ReviewStore


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def read_all(read_page):
    items = []
    cursor = None
    while page := read_page(after=cursor, limit=2):
        items.extend(page)
        last = page[-1].get("ticket", page[-1])
        cursor = last["task_id"]
    return items


def seed(store):
    expected = {}
    for i in range(12):
        issuer = f"issuer-{i:02d}"
        period = "FY" if i % 2 == 0 else "H1"
        source = f"synthetic/{issuer}/2024"
        cell = f"sales-{period}"
        store.start(issuer, {"issuer": issuer, "period": period})
        first = store.submit(issuer, 0, {"issuer": issuer, "period": "Q4", "source": source, "cell": "sales-Q4"})
        check(store.decide(first, "revise", feedback={"cell": cell}) == "revise", issuer)
        expected[issuer] = {"issuer": issuer, "period": period, "source": source, "cell": cell}
    return expected


def repair(job, writer):
    ticket = job["ticket"]
    return {**ticket["target"], "source": ticket["candidate"]["source"], "cell": job["feedback"]["cell"],
            "writer": writer}


def interrupted(db):
    store = ReviewStore(db)
    for job in read_all(store.revision_page)[:3]:
        ticket = job["ticket"]
        store.submit(ticket["task_id"], ticket["revision"], repair(job, "interrupted"))
    os._exit(23)  # No receipts or task IDs are dispatched.


def researcher(db, name, barrier, results):
    store = ReviewStore(db)
    jobs = read_all(store.revision_page)
    barrier.wait(timeout=30)
    outcomes = {}
    retries = 0
    for job in jobs:
        ticket = job["ticket"]
        task, revision = ticket["task_id"], ticket["revision"]
        candidate = repair(job, name)
        try:
            receipt = store.submit(task, revision, candidate)
        except ValueError:
            winner = store.pending(task)
            check(winner and winner["revision"] == revision + 1 and winner["candidate"] != candidate,
                  f"{task}: no competing candidate after rejected submission")
            outcomes[task] = "conflict"
        else:
            check(store.submit(task, revision, candidate) == receipt, f"{task}: lost receipt on retry")
            retries += 1
            outcomes[task] = "submitted"
    results.put((outcomes, retries))


def reviewer(db, name, barrier, results):
    store = ReviewStore(db)
    tickets = read_all(store.pending_page)
    barrier.wait(timeout=30)
    outcomes = {ticket["task_id"]: store.decide(ticket, "accept") for ticket in tickets}
    results.put((outcomes, 0))


def run_workers(ctx, fn, args, expected_exit):
    workers = [ctx.Process(target=fn, args=a) for a in args]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(45)
            check(worker.exitcode == expected_exit, f"{worker.name} exited with {worker.exitcode}")
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(5)


def run_pair(ctx, db, fn, expected_ids, expected_outcomes):
    barrier, results = ctx.Barrier(2), ctx.Queue()
    try:
        run_workers(ctx, fn, [(db, name, barrier, results) for name in ("left", "right")], 0)
        first, second = (results.get(timeout=10) for _ in range(2))
    finally:
        results.close()
        results.join_thread()
    totals = Counter()
    check(first[0].keys() == second[0].keys() == expected_ids, f"{fn.__name__} discovered wrong tasks")
    for task in expected_ids:
        pair = [first[0][task], second[0][task]]
        check(sorted(pair) == expected_outcomes, f"{task}: unexpected {fn.__name__} outcomes {pair}")
        totals.update(pair)
    return totals, first[1] + second[1]


def replay(db):
    ctx = multiprocessing.get_context("spawn")
    store = ReviewStore(db)
    expected = seed(store)
    run_workers(ctx, interrupted, [(db,)], 23)
    recovered = {t["task_id"] for t in read_all(store.pending_page)}
    check(len(recovered) == 3, "lost a submission after process exit")
    remaining = expected.keys() - recovered
    submissions, retries = run_pair(ctx, db, researcher, remaining, ["conflict", "submitted"])
    approvals, _ = run_pair(ctx, db, reviewer, expected.keys(), ["duplicate", "published"])

    writers = Counter()
    for task, correct in expected.items():
        result = store.result(task)
        candidate = result["published"]
        check(result["revision"] == 2 and result["status"] == "published", f"{task}: unpublished")
        writer = candidate["writer"]
        check(writer in ({"interrupted"} if task in recovered else {"left", "right"}), f"{task}: wrong writer")
        check(candidate == {**correct, "writer": writer}, f"{task}: wrong period, source, issuer or cell")
        writers[writer] += 1
    check(not store.pending_page() and not store.revision_page(), "outstanding work after publication")
    return {"synthetic_tasks_verified": sum(writers.values()), "submissions_recovered_after_exit": len(recovered),
            "distinct_candidates_computed": len(recovered) + submissions.total(),
            "competing_submissions": submissions, "identical_submission_retries": retries,
            "approval_deliveries": approvals.total(), "approval_outcomes": approvals, "winners": writers}


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(replay(Path(directory) / "reviews.sqlite"), indent=2, sort_keys=True))
