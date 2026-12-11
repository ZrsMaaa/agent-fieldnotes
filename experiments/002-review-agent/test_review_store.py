"""Cross-process and black-box contracts for binding a review to a submitted draft."""

import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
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
    elif operation == "return":
        ticket, feedback = payload
        outcome = store.decide(ticket, "revise", feedback=feedback)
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


def replay_financial_call(role, **request):
    directory = Path(__file__).resolve().parent
    request["table"] = json.loads((directory.parent / "006-claim-check" / "apple.json").read_bytes())
    calls = json.loads((directory / "model-handoff.json").read_bytes())["calls"]
    answers = [call["answer"] for call in calls if call["role"] == role and call["request"] == request]
    if len(answers) != 1:
        raise AssertionError(f"Recovered {role} input does not match a recorded call")
    return answers[0]


def return_draft_then_exit(db):
    store = ReviewStore(db)
    ticket, = store.pending_page()
    review = replay_financial_call("reviewer", target=ticket["target"], candidate=ticket["candidate"])
    outcome = store.decide(ticket, review["decision"], feedback=review["feedback"])
    os._exit(23 if outcome == "revise" else 1)


def resubmit_after_restart(db):
    store = ReviewStore(db)
    job, = store.revision_page()
    ticket = job["ticket"]
    updated = replay_financial_call("researcher", target=ticket["target"],
                                    previous=ticket["candidate"], feedback=job["feedback"])
    store.submit(ticket["task_id"], ticket["revision"], updated)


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

    def test_new_researcher_can_resume_after_reviewer_exits(self):
        self.store.submit("A", 0, self.quarter)
        ctx = multiprocessing.get_context("spawn")
        for worker, expected in [(return_draft_then_exit, 23), (resubmit_after_restart, 0)]:
            child = ctx.Process(target=worker, args=(self.path,))
            child.start()
            try:
                child.join(15)
                self.assertEqual(child.exitcode, expected)
            finally:
                if child.is_alive():
                    child.terminate()
                    child.join(5)
        self.assertEqual(self.store.revision_page(), [])
        updated, = self.store.pending_page()
        self.assertEqual(updated["candidate"], self.annual)
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(self.store.decide(updated, "accept"), "published")
        self.assertEqual(self.store.result("A")["published"], self.annual)

    def test_first_feedback_survives_redelivery_conflict_and_late_review(self):
        ticket = self.store.submit("A", 0, self.quarter)
        reason = {"mismatches": ["target.period"], "comment": "请复核全年数"}
        self.assertEqual(self.store.decide(ticket, "revise", feedback=reason), "revise")
        reopened = ReviewStore(self.path)
        self.assertEqual(reopened.decide(ticket, "revise", feedback=dict(reversed(reason.items()))), "duplicate")
        self.assertEqual(reopened.decide(ticket, "revise", feedback="different reason"), "conflict")
        self.assertEqual(reopened.decide(ticket, "accept"), "conflict")
        self.assertEqual(reopened.revision_page(), [{"ticket": ticket, "feedback": reason}])
        self.assertEqual(reopened.revision_request("A"), {"ticket": ticket, "feedback": reason})
        next_ticket = reopened.submit("A", 1, self.annual)
        self.assertEqual(reopened.decide(ticket, "revise", feedback=reason), "duplicate")
        self.assertEqual(reopened.revision_page(), [])
        self.assertIsNone(reopened.revision_request("A"))
        self.assertEqual(reopened.pending_page(), [next_ticket])

    def test_two_reviewers_returning_different_feedback_keep_one_intact(self):
        ticket = self.store.submit("A", 0, self.quarter)
        reasons = ["Wrong period", "Please cite the annual sales column"]
        self.assertEqual(self.race([("return", (ticket, reason)) for reason in reasons]), ["conflict", "revise"])
        job, = ReviewStore(self.path).revision_page()
        self.assertEqual(job["ticket"], ticket)
        self.assertIn(job["feedback"], reasons)
        self.assertEqual(self.store.decide(ticket, "revise", feedback=job["feedback"]), "duplicate")

    def test_invalid_feedback_leaves_current_ticket_pending(self):
        ticket = self.store.submit("A", 0, self.quarter)
        for decision, feedback in [("accept", "approve"), ("revise", {"reason": float("nan")})]:
            with self.subTest(decision=decision):
                self.assertEqual(self.store.decide(ticket, decision, feedback=feedback), "invalid")
        self.assertEqual(self.store.pending_page(), [ticket])
        self.assertEqual(self.store.revision_page(), [])

    def test_revision_pages_only_discover_current_returned_drafts(self):
        tickets = {}
        for key in "DBCA":
            self.store.start(key, self.target)
            tickets[key] = self.store.submit(key, 0, self.quarter)
        for key in "ACD":
            self.store.decide(tickets[key], "revise", feedback=key)
        self.store.decide(tickets["B"], "accept")
        self.assertIsNone(self.store.revision_request("B"))
        with self.assertRaises(ValueError):
            self.store.revision_request("unknown")
        first = [{"ticket": tickets[key], "feedback": key} for key in "AC"]
        self.assertEqual(self.store.revision_page(limit=2), first)
        self.assertEqual(self.store.revision_page(after="C", limit=2),
                         [{"ticket": tickets["D"], "feedback": "D"}])
        self.store.submit("C", 1, self.annual)
        self.assertEqual([job["ticket"]["task_id"] for job in self.store.revision_page()], ["A", "D"])

    def test_upgrade_preserves_existing_review_decisions_and_tickets(self):
        # This is the on-disk schema used before feedback was saved.
        old_path = self.path.with_name("existing.sqlite")
        with sqlite3.connect(old_path) as db:
            db.executescript("""
                CREATE TABLE tasks(id TEXT PRIMARY KEY, target TEXT NOT NULL);
                CREATE TABLE revisions(task_id TEXT NOT NULL REFERENCES tasks(id),
                  revision INTEGER NOT NULL CHECK(revision > 0), candidate TEXT NOT NULL,
                  decision TEXT CHECK(decision IN ('accept', 'revise')), PRIMARY KEY(task_id, revision));
            """)
            for key, verdict in [("A", "revise"), ("B", "accept"), ("C", None)]:
                db.execute("INSERT INTO tasks VALUES (?, ?)", (key, json.dumps(self.target)))
                db.execute("INSERT INTO revisions VALUES (?, 1, ?, ?)", (key, json.dumps(self.quarter), verdict))
        db.close()
        upgraded = ReviewStore(old_path)
        job, = upgraded.revision_page()
        self.assertIsNone(job["feedback"])
        self.assertEqual(job["ticket"]["candidate"], self.quarter)
        self.assertEqual(upgraded.decide(job["ticket"], "revise"), "duplicate")
        self.assertEqual(upgraded.result("B")["published"], self.quarter)
        pending, = upgraded.pending_page()
        self.assertEqual(upgraded.decide(pending, "revise", feedback="Use the annual period"), "revise")
        jobs = ReviewStore(old_path).revision_page()
        self.assertEqual([(job["ticket"]["task_id"], job["feedback"]) for job in jobs],
                         [("A", None), ("C", "Use the annual period")])


if __name__ == "__main__":
    unittest.main()
