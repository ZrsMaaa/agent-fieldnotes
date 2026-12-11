"""Cross-process and black-box contracts for binding a review to a submitted draft."""

import json
import multiprocessing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from review_store import ReviewStore


def race_operation(db, operation, payload, ready, start, answers):
    store = ReviewStore(db)
    if operation == "discover_and_accept":
        payload, = store.pending_page(limit=1)
        operation = "accept"
    ready.put(True)
    if not start.wait(15):
        raise RuntimeError("Parent did not release the race")
    if operation == "accept":
        outcome = store.decide(payload, "accept")
    else:
        try:
            store.submit("A", 1, payload)
        except ValueError:
            outcome = "submission_rejected"
        else:
            outcome = "submitted"
    answers.put(outcome)


def commit_without_dispatch(db, candidate):
    ReviewStore(db).submit("A", 0, candidate)
    os._exit(23)


class ReviewStoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "tasks.sqlite"
        self.store = ReviewStore(self.path)
        fixtures = Path(__file__).resolve().parents[1] / "006-claim-check"
        self.annual = json.loads((fixtures / "correct-year.json").read_bytes())
        self.quarter = json.loads((fixtures / "quarter-answer.json").read_bytes())
        self.target = json.loads((fixtures / "annual-question.json").read_bytes())
        self.store.start("A", self.target)

    def test_delayed_accept_cannot_publish_replacement(self):
        older = self.store.submit("A", 0, self.annual)
        latest = self.store.submit("A", 1, self.quarter)
        self.assertEqual(self.store.decide(older, "accept"), "stale")
        self.assertEqual(self.store.decide(latest, "revise"), "revise")
        self.assertIsNone(self.store.result("A")["published"])
        repaired = self.store.submit("A", 2, self.annual)
        self.assertEqual(self.store.decide(repaired, "accept"), "published")
        self.assertEqual(self.store.result("A")["published"], self.annual)

    def test_delayed_rejection_cannot_block_corrected_draft(self):
        older = self.store.submit("A", 0, self.quarter)
        latest = self.store.submit("A", 1, self.annual)
        self.assertEqual(self.store.decide(older, "revise"), "stale")
        self.assertEqual(self.store.decide(latest, "accept"), "published")
        self.assertEqual(self.store.result("A")["published"], self.annual)

    def test_duplicate_revise_and_conflicting_accept_preserve_outcome_after_restart(self):
        ticket = self.store.submit("A", 0, self.quarter)
        self.assertEqual(self.store.decide(ticket, "revise"), "revise")
        fresh = ReviewStore(self.path)
        self.assertEqual(fresh.decide(ticket, "revise"), "duplicate")
        self.assertEqual(fresh.decide(ticket, "accept"), "conflict")
        self.assertIsNone(fresh.result("A")["published"])

    def test_tampered_or_cross_task_reply_cannot_publish(self):
        a = self.store.submit("A", 0, self.annual)
        self.store.start("B", {**self.target, "period": "Q4"})
        b = self.store.submit("B", 0, self.quarter)
        for changes in ({"digest": "f" * 64}, {"candidate": self.quarter}, {"target": b["target"]},
                        {"task_id": "B"}, {"revision": 99}):
            with self.subTest(fields=list(changes)):
                self.assertEqual(self.store.decide({**a, **changes}, "accept"), "invalid")
                self.assertIsNone(self.store.result("A")["published"])
                self.assertIsNone(self.store.result("B")["published"])
        self.assertEqual(self.store.decide(b, "accept"), "published")
        self.assertEqual(self.store.decide(a, "accept"), "published")
        self.assertEqual(self.store.result("A")["published"], self.annual)
        self.assertEqual(self.store.result("B")["published"], self.quarter)

    def test_task_identity_separates_identical_drafts_and_targets(self):
        self.store.start("B", self.target)
        a = self.store.submit("A", 0, self.annual)
        b = self.store.submit("B", 0, self.annual)
        self.assertEqual(self.store.decide({**a, "task_id": "B"}, "accept"), "invalid")
        self.assertIsNone(self.store.result("B")["published"])
        self.assertEqual(self.store.decide(b, "accept"), "published")
        self.assertIsNone(self.store.result("A")["published"])

    def test_retry_and_competing_submission_from_same_base(self):
        ticket = self.store.submit("A", 0, self.annual)
        self.assertEqual(self.store.submit("A", 0, self.annual), ticket)
        with self.assertRaises(ValueError):
            self.store.submit("A", 0, self.quarter)
        self.assertEqual(self.store.result("A")["revision"], 1)
        self.assertEqual(self.store.decide(ticket, "accept"), "published")
        with self.assertRaises(ValueError):
            self.store.submit("A", 1, self.quarter)
        self.assertEqual(self.store.result("A")["published"], self.annual)

    def test_invalid_candidate_does_not_consume_a_revision(self):
        for invalid in (None, [], 12, "no answer"):
            with self.subTest(candidate=invalid), self.assertRaises(ValueError):
                self.store.submit("A", 0, invalid)
        self.assertEqual(self.store.result("A")["revision"], 0)
        self.assertIsNone(self.store.pending("A"))
        self.assertEqual(self.store.submit("A", 0, self.annual)["revision"], 1)

    def race(self, operations):
        ctx = multiprocessing.get_context("spawn")
        ready, answers = ctx.Queue(), ctx.Queue()
        self.addCleanup(ready.close)
        self.addCleanup(answers.close)
        start = ctx.Event()
        children = [ctx.Process(target=race_operation, args=(self.path, name, payload, ready, start, answers))
                    for name, payload in operations]
        try:
            for child in children:
                child.start()
            for _ in children:
                ready.get(timeout=15)
            start.set()
            outcomes = sorted(answers.get(timeout=15) for _ in children)
            for child in children:
                child.join(10)
                self.assertEqual(child.exitcode, 0)
        finally:
            for child in children:
                if child.is_alive():
                    child.terminate()
                    child.join(5)
        return outcomes

    def test_two_processes_delivering_one_accept_only_publish_once(self):
        ticket = self.store.submit("A", 0, self.annual)
        self.assertEqual(self.race([("accept", ticket), ("accept", ticket)]), ["duplicate", "published"])
        self.assertEqual(ReviewStore(self.path).result("A")["published"], self.annual)

    def test_two_processes_racing_a_new_draft_and_an_older_accept(self):
        ticket = self.store.submit("A", 0, self.annual)
        outcomes = self.race([("accept", ticket), ("submit", self.quarter)])
        result = ReviewStore(self.path).result("A")
        if outcomes == ["published", "submission_rejected"]:
            self.assertEqual(result["revision"], 1)
            self.assertEqual(result["published"], self.annual)
        else:
            self.assertEqual(outcomes, ["stale", "submitted"])
            self.assertEqual(result["revision"], 2)
            self.assertIsNone(result["published"])
            latest = self.store.pending("A")
            self.assertEqual(latest["candidate"], self.quarter)
            self.assertEqual(self.store.decide(latest, "revise"), "revise")

    def test_recover_ticket_after_committed_submit_loses_its_response(self):
        child = multiprocessing.get_context("spawn").Process(
            target=commit_without_dispatch, args=(self.path, self.annual))
        child.start()
        try:
            child.join(15)
            self.assertEqual(child.exitcode, 23)
        finally:
            if child.is_alive():
                child.terminate()
                child.join(5)
        reopened = ReviewStore(self.path)
        pending, = reopened.pending_page()
        self.assertEqual(pending["candidate"], self.annual)
        self.assertEqual(pending["target"], self.target)
        self.assertEqual(pending["revision"], 1)
        self.assertEqual(reopened.decide(pending, "accept"), "published")
        self.assertEqual(ReviewStore(self.path).decide(pending, "accept"), "duplicate")
        self.assertIsNone(reopened.pending("A"))
        self.assertEqual(reopened.result("A")["published"], self.annual)

    def test_discover_latest_pending_revisions_across_pages(self):
        for task_id in ("C", "D", "E", "B", "F"):
            self.store.start(task_id, self.target)
        self.store.submit("A", 0, self.quarter)
        first = self.store.submit("A", 1, self.annual)
        for task_id, decision in [("B", "accept"), ("D", "revise")]:
            self.store.submit(task_id, 0, self.quarter)
            self.store.decide(self.store.submit(task_id, 1, self.annual), decision)
        last = self.store.submit("F", 0, self.annual)
        middle = self.store.submit("E", 0, self.quarter)

        fresh = ReviewStore(self.path)
        page = fresh.pending_page(limit=2)
        self.assertEqual(page, [first, middle])
        fresh.decide(middle, "revise")
        # Work appearing before the cursor belongs to the next scan.
        new = fresh.submit("C", 0, self.annual)
        self.assertEqual(fresh.pending_page(after=page[-1]["task_id"], limit=2), [last])
        self.assertEqual(fresh.pending_page(after="F", limit=2), [])
        self.assertEqual(fresh.pending_page(), [first, new, last])

    def test_pending_page_rejects_unbounded_limits_and_invalid_cursors(self):
        for limit in (-1, 0, True, 1.5, 2**63):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                self.store.pending_page(limit=limit)
        for cursor in ("", 1):
            with self.subTest(cursor=cursor), self.assertRaises(ValueError):
                self.store.pending_page(after=cursor)

    def test_dispatchers_can_discover_same_ticket_and_decide_it_once(self):
        self.store.submit("A", 0, self.annual)
        ops = [("discover_and_accept", None)] * 2
        self.assertEqual(self.race(ops), ["duplicate", "published"])
        self.assertEqual(self.store.result("A")["published"], self.annual)
        self.assertEqual(self.store.pending_page(), [])


if __name__ == "__main__":
    unittest.main()
