"""Exercise queue discovery from a database path, including competing processes."""

import asyncio
from multiprocessing import get_context
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from review_store import ReviewStore
from revision_worker import run_next_revision


def revise_one(path, both_generating):
    async def generate(job):
        # Neither worker can submit until both have entered generation.
        await asyncio.to_thread(both_generating.wait, 30)
        return {"correction": job["feedback"]}

    ticket = asyncio.run(run_next_revision(ReviewStore(path), generate))
    if ticket is None:
        raise RuntimeError("Worker could not find its own returned draft")


def leave_with_claim(path, receipt):
    with patch("review_store.time.time_ns", return_value=0):
        job = ReviewStore(path).claim_next_revision(ttl_seconds=1)
    receipt.write_text(job["token"], encoding="ascii")
    os._exit(23)


class QueueRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "tasks.sqlite"
        self.store = ReviewStore(self.path)

    def return_draft(self, task_id):
        self.store.start(task_id, {"target": task_id})
        draft = self.store.submit(task_id, 0, {"draft": task_id})
        self.store.decide(draft, "revise", feedback=f"fix {task_id}")
        return draft

    def test_discovers_only_available_heads_in_task_order(self):
        self.store.start("0-empty", {})
        for task_id in ("F", "D", "C", "B", "A"):
            self.return_draft(task_id)
        self.store.claim_revision("A", 1)
        self.store.submit("B", 1, {"state": "pending"})
        published = self.store.submit("C", 1, {"state": "done"})
        self.store.decide(published, "accept")
        current = self.store.submit("D", 1, {"draft": "updated"})
        self.store.decide(current, "revise", feedback="fix updated D")

        first = self.store.claim_next_revision()
        self.assertEqual(first["ticket"], current)
        self.assertEqual(first["feedback"], "fix updated D")
        self.assertEqual(self.store.claim_next_revision()["ticket"]["task_id"], "F")
        self.assertIsNone(self.store.claim_next_revision())
        self.assertEqual([job["ticket"]["task_id"] for job in self.store.revision_page()], ["A", "D", "F"])

    def test_workers_overlapping_in_generation_repair_distinct_tasks(self):
        for task_id in ("A", "B"):
            self.return_draft(task_id)
        ctx = get_context("spawn")
        both_generating = ctx.Barrier(2)
        workers = [ctx.Process(target=revise_one, args=(self.path, both_generating)) for _ in range(2)]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(60)
                self.assertEqual(worker.exitcode, 0)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
        pending = self.store.pending_page()
        self.assertEqual([(t["task_id"], t["revision"], t["candidate"]) for t in pending],
                         [("A", 2, {"correction": "fix A"}), ("B", 2, {"correction": "fix B"})])

    def test_scopes_match_the_complete_stored_target_and_skip_live_claims(self):
        target = {"issuer": "甲", "periods": ["FY", "Q4"], "filters": {"year": 2024, "audited": True}}
        equivalent = {"filters": {"audited": True, "year": 2024}, "periods": ["FY", "Q4"], "issuer": "甲"}
        qualified = {**target, "currency": "USD"}
        for task_id, goal in (("A", qualified), ("B", target), ("C", target)):
            self.store.start(task_id, goal)
            # The rejected drafts deliberately claim a target the task does not have.
            draft = self.store.submit(task_id, 0, target if task_id == "A" else qualified)
            self.store.decide(draft, "revise")

        self.assertIsNone(self.store.claim_next_revision(eligible_targets=iter(())))
        first = self.store.claim_next_revision(eligible_targets=iter([{"other": True}, equivalent]))
        self.assertEqual(first["ticket"]["task_id"], "B")
        other = ReviewStore(self.path)
        second = other.claim_next_revision(eligible_targets=[equivalent])
        self.assertEqual(second["ticket"]["task_id"], "C")
        self.assertIsNone(other.claim_next_revision(eligible_targets=[equivalent]))
        self.assertEqual(other.claim_next_revision(eligible_targets=None)["ticket"]["task_id"], "A")

    def test_specialists_can_generate_at_the_same_time_from_the_same_database(self):
        for task_id in ("A", "B"):
            self.return_draft(task_id)

        async def run():
            started, finish = asyncio.Event(), asyncio.Event()

            async def repair_b(job):
                self.assertEqual(job["ticket"]["target"], {"target": "B"})
                started.set()
                await finish.wait()
                return {"fixed": "B"}

            async def repair_a(job):
                self.assertEqual(job["ticket"]["target"], {"target": "A"})
                return {"fixed": "A"}

            first = asyncio.create_task(run_next_revision(self.store, repair_b, eligible_targets=[{"target": "B"}]))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                second = await run_next_revision(ReviewStore(self.path), repair_a, eligible_targets=[{"target": "A"}])
                self.assertEqual(second["task_id"], "A")
            finally:
                finish.set()
                repaired_b = await first
            self.assertEqual(repaired_b["task_id"], "B")

        asyncio.run(run())
        self.assertEqual([(t["revision"], t["candidate"]) for t in self.store.pending_page()],
                         [(2, {"fixed": "A"}), (2, {"fixed": "B"})])

    def test_restart_can_take_abandoned_work_at_expiry_and_fences_old_result(self):
        original = self.return_draft("A")
        receipt = self.path.with_suffix(".token")
        worker = get_context("spawn").Process(target=leave_with_claim, args=(self.path, receipt))
        worker.start()
        try:
            worker.join(30)
            self.assertEqual(worker.exitcode, 23)
        finally:
            if worker.is_alive():
                worker.terminate()
                worker.join()
        old_token = receipt.read_text(encoding="ascii")
        reopened = ReviewStore(self.path)
        with patch("review_store.time.time_ns", return_value=999_999_999) as clock:
            self.assertIsNone(reopened.claim_next_revision())
            clock.return_value = 1_000_000_000
            self.assertIsNone(reopened.claim_next_revision(not_after_ns=clock.return_value))
            replacement = reopened.claim_next_revision()
            self.assertEqual(replacement["ticket"], original)
            self.assertNotEqual(replacement["token"], old_token)
            with self.assertRaises(ValueError):
                reopened.submit("A", 1, {"worker": "late"}, claim_token=old_token)
            corrected = reopened.submit("A", 1, {"worker": "new"}, claim_token=replacement["token"])
        self.assertEqual(reopened.pending("A"), corrected)
