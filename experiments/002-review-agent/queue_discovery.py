"""Count SQLite write transactions needed to find one available returned draft."""

import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from review_store import ReviewStore


class TracedStore(ReviewStore):
    write_begins = 0

    def _connect(self):
        db = super()._connect()
        db.set_trace_callback(self._count_begin)
        return db

    def _count_begin(self, statement):
        if statement == "BEGIN IMMEDIATE":
            self.write_begins += 1


def seed(path, active):
    store = ReviewStore(path)
    for index in range(active + 1):
        key = f"task-{index:04d}"
        store.start(key, {"goal": key})
        ticket = store.submit(key, 0, {"draft": key})
        feedback = f"Revise {key}"
        if store.decide(ticket, "revise", feedback=feedback) != "revise":
            raise AssertionError(f"Failed to return {key}")
        if index < active and store.claim_revision(key, 1, ttl_seconds=3600) is None:
            raise AssertionError(f"Failed to seed an active lease for {key}")
    return {"ticket": ticket, "feedback": feedback}


def scan(store):
    cursor = None
    while page := store.revision_page(after=cursor):
        for request in page:
            ticket = request["ticket"]
            job = store.claim_revision(ticket["task_id"], ticket["revision"])
            if job is not None:
                return job
        cursor = page[-1]["ticket"]["task_id"]
    return None


def compare(directory, active=500):
    original = directory / "seed.sqlite"
    expected = seed(original, active)
    counts = {}
    for name, acquire in (("scan", scan), ("atomic", ReviewStore.claim_next_revision)):
        path = directory / f"{name}.sqlite"
        copyfile(original, path)  # All seed connections have closed.
        store = TracedStore(path)
        before = store.write_begins
        job = acquire(store)
        counts[name] = store.write_begins - before
        if job is None or job["ticket"] != expected["ticket"] or job["feedback"] != expected["feedback"]:
            raise AssertionError(f"{name} did not acquire the expected returned draft")
        ticket = job["ticket"]
        receipt = store.submit(ticket["task_id"], ticket["revision"], {"fixed": True}, claim_token=job["token"])
        if store.decide(receipt, "accept") != "published":
            raise AssertionError(f"{name} did not produce a usable claim")
    if counts != {"scan": active + 1, "atomic": 1}:
        raise AssertionError(f"Unexpected acquisition counts {counts}")
    return {"active_leases": active, "published_task": expected["ticket"]["task_id"], "write_transactions": counts}


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(compare(Path(directory)), indent=2))
