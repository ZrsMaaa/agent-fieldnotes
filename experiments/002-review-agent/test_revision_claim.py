"""Exercise acquisition, expiry and takeover through the public store API."""

import json
from multiprocessing import get_context
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest

from review_store import ReviewStore


def exit_with_abandoned_claim(path, receipt):
    claim = ReviewStore(path).claim_revision("A", 1, ttl_seconds=1)
    # The receipt is only for the test's simulated late delivery.
    receipt.write_text(json.dumps(claim), encoding="utf-8")
    os._exit(23)


class RevisionClaimTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "tasks.sqlite"
        self.store = ReviewStore(self.path)
        self.store.start("A", {"period": "FY"})
        self.original = self.store.submit("A", 0, {"period": "Q4"})
        self.store.decide(self.original, "revise", feedback="use FY")

    def test_restart_recovers_an_abandoned_claim_and_fences_late_results(self):
        receipt = self.path.with_name("lost-claim.json")
        child = get_context("spawn").Process(target=exit_with_abandoned_claim, args=(self.path, receipt))
        child.start()
        try:
            child.join(10)
            self.assertEqual(child.exitcode, 23)
        finally:
            if child.is_alive():
                child.terminate()
                child.join(5)
        old = json.loads(receipt.read_text(encoding="utf-8"))
        reopened = ReviewStore(self.path)
        [job] = reopened.revision_page()
        self.assertEqual(job, {"ticket": self.original, "feedback": "use FY"})
        limit = time.monotonic() + 10
        while (new := reopened.claim_revision(job["ticket"]["task_id"], job["ticket"]["revision"])) is None:
            if time.monotonic() >= limit:
                self.fail("A crashed worker continued to hold the task")
            time.sleep(0.025)
        self.assertNotEqual(new["token"], old["token"])
        with self.assertRaises(ValueError):
            self.store.submit("A", 1, {"period": "obsolete"}, claim_token=old["token"])
        answer = {"period": "FY"}
        ticket = reopened.submit("A", 1, answer, claim_token=new["token"])
        self.assertEqual(self.store.submit("A", 1, answer, claim_token=new["token"]), ticket)
        self.assertEqual(self.store.decide(ticket, "accept"), "published")
        self.assertEqual(self.store.result("A")["published"], answer)

    def test_active_claim_is_bound_to_one_task_and_revision(self):
        self.assertIsNone(self.store.claim_revision("A", 2))
        claim = self.store.claim_revision("A", 1)
        self.assertEqual(claim["ticket"], self.original)
        self.assertEqual(claim["feedback"], "use FY")
        self.assertIsNone(ReviewStore(self.path).claim_revision("A", 1))
        with self.assertRaises(ValueError):
            self.store.submit("A", 1, {})
        self.store.start("B", {})
        with self.assertRaises(ValueError):
            self.store.submit("B", 0, {}, claim_token=claim["token"])
        b = self.store.submit("B", 0, {})
        self.store.decide(b, "revise")
        self.store.claim_revision("B", 1)
        with self.assertRaises(ValueError):
            self.store.submit("B", 1, {}, claim_token=claim["token"])
        second = self.store.submit("A", 1, {}, claim_token=claim["token"])
        self.assertIsNone(self.store.claim_revision("A", 2))
        self.store.decide(second, "revise")
        with self.assertRaises(ValueError):
            self.store.submit("A", 2, {}, claim_token=claim["token"])
        self.assertNotEqual(self.store.claim_revision("A", 2)["token"], claim["token"])

    def test_expired_holder_cannot_submit_even_before_takeover(self):
        claim = self.store.claim_revision("A", 1, ttl_seconds=0.01)
        time.sleep(0.03)
        for token in (None, claim["token"]):
            with self.subTest(token_missing=token is None), self.assertRaises(ValueError):
                self.store.submit("A", 1, {}, claim_token=token)
        self.assertIsNone(self.store.result("A")["published"])
        replacement = self.store.claim_revision("A", 1)
        self.assertNotEqual(replacement["token"], claim["token"])

    def test_writer_using_the_previous_insert_cannot_replace_a_claimed_draft(self):
        # The pre-lease client writes these same three columns into revisions.
        # Keep its connection open across another worker's claim.
        legacy = sqlite3.connect(self.path)
        self.addCleanup(legacy.close)
        self.assertEqual(legacy.execute("SELECT max(revision) FROM revisions WHERE task_id='A'").fetchone(), (1,))
        claim = ReviewStore(self.path).claim_revision("A", 1)
        with self.assertRaises(sqlite3.IntegrityError), legacy:
            legacy.execute("INSERT INTO revisions(task_id, revision, candidate) VALUES (?, ?, ?)",
                           ("A", 2, '{"period":"wrong"}'))
        self.assertEqual(self.store.revision_request("A")["ticket"], self.original)
        ticket = self.store.submit("A", 1, {"period": "FY"}, claim_token=claim["token"])
        self.assertEqual(self.store.pending("A"), ticket)

    def test_invalid_duration_does_not_take_the_claim(self):
        for ttl in (0, -1, True, float("inf"), float("nan"), 2**65):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                self.store.claim_revision("A", 1, ttl_seconds=ttl)
        self.assertIsNotNone(self.store.claim_revision("A", 1))
