from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from review_store import ReviewStore


@unittest.skipUnless(find_spec("langgraph"), "requires the LangGraph experiment dependencies")
class CheckpointHandoffTests(unittest.TestCase):
    def setUp(self):
        from langgraph.checkpoint.memory import InMemorySaver
        from checkpoint_handoff import ReportArchive, build_graph

        directory = Path(self.enterContext(TemporaryDirectory()))
        self.store = ReviewStore(directory / "reviews.sqlite")
        self.archive = ReportArchive(directory / "reports.sqlite")
        self.graph = build_graph(InMemorySaver(), self.store.decide, self.archive.record)
        self.thread = {"configurable": {"thread_id": "reused-review-thread"}}

    def draft(self, name):
        self.store.start(name, {"period": "FY"})
        return self.store.submit(name, 0, {"period": "FY", "name": name})

    def deliver(self, ticket, decision, **extra):
        review = {"ticket": ticket, "decision": decision, **extra}
        return self.graph.invoke({"review": review}, self.thread, durability="sync")

    def test_only_the_approved_version_can_reach_the_archive(self):
        returned = self.draft("returned")
        note = {"period": "Review the annual figures"}
        self.store.decide(returned, "revise", feedback=note)
        replacement = self.store.submit("returned", 1, {"period": "Q4"})
        delayed = self.draft("delayed")
        self.store.submit("delayed", 1, {"period": "Q4"})
        approved = self.draft("approved")
        self.deliver(approved, "accept")

        for ticket, decision, extra, expected in (
            (returned, "revise", {"feedback": note}, "duplicate"),
            (returned, "accept", {}, "conflict"),
            (delayed, "accept", {}, "stale"),
            ({**approved, "candidate": {"changed": True}}, "accept", {}, "invalid"),
        ):
            with self.subTest(outcome=expected):
                state = self.deliver(ticket, decision, **extra)
                self.assertEqual(state["review_outcome"], expected)
                self.assertIsNone(state["archive_outcome"])
                self.assertEqual(self.archive.tickets(), [approved])
        self.assertEqual(self.store.pending("returned"), replacement)

    def test_new_envelope_on_same_thread_does_not_inherit_rejection_feedback(self):
        returned = self.draft("returned")
        self.deliver(returned, "revise", feedback="Wrong period")
        other = self.draft("approved")
        state = self.deliver(other, "accept")
        self.assertEqual(state["review_outcome"], "published")
        self.assertEqual(self.archive.tickets(), [other])
        retried = self.deliver(other, "accept")
        self.assertEqual(retried["review_outcome"], "duplicate")
        self.assertEqual(self.archive.tickets(), [other])

    def test_parallel_archive_retries_preserve_the_exact_ticket(self):
        approved = self.draft("approved")
        self.store.decide(approved, "accept")
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self.archive.record, [approved] * 8))
        self.assertCountEqual(results, ["inserted"] + ["existing"] * 7)
        with self.assertRaises(ValueError):
            self.archive.record({**approved, "candidate": {"period": "Q4"}})
        self.assertEqual(self.archive.tickets(), [approved])
