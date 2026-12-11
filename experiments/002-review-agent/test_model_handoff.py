import asyncio
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from model_handoff import trial
from review_store import ReviewStore


class ModelHandoffTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = ReviewStore(Path(directory.name) / "reviews.sqlite")
        self.record = json.loads(Path(__file__).with_name("model-handoff.json").read_bytes())

    def test_recorded_trial_with_another_researchers_returned_draft(self):
        self.store.start("another-task", {"question": "other year"})
        ticket = self.store.submit("another-task", 0, {"period": "Q1"})
        self.store.decide(ticket, "revise", feedback="Use Q2")
        calls = iter(self.record["calls"])

        async def replay(role, request):
            call = next(calls)
            self.assertEqual((role, request), (call["role"], call["request"]))
            return call["answer"]

        self.assertEqual(asyncio.run(trial(self.store, replay)), self.record["result"])
        self.assertEqual(self.store.revision_page(), [{"ticket": ticket, "feedback": "Use Q2"}])

    def test_evidence_override_gives_the_researcher_the_reason(self):
        async def approve_every_claim(role, request):
            if role == "reviewer":
                return {"decision": "accept", "feedback": "Approved"}
            self.assertIn("target.period", request["feedback"])
            annual = self.record["result"]["final"]["published"]
            return {**annual, "citation": {**annual["citation"], "cell_id": "unknown-cell"}}

        result = asyncio.run(trial(self.store, approve_every_claim))
        self.assertEqual(result["final"]["status"], "revise")
        self.assertIsNone(result["final"]["published"])
        request = self.store.revision_request(result["final"]["task_id"])
        self.assertIn("cell_not_found", request["feedback"])


@unittest.skipUnless(find_spec("ag2"), "requires the AG2 experiment dependencies")
class AG2HandoffTests(unittest.TestCase):
    def test_repair_one_task_while_another_has_an_unresolvable_citation(self):
        from ag2 import Agent
        from reliable_handoff import RuleConfig, apply_verdict, ask, correct_period, load, research, reviewer_for

        with TemporaryDirectory() as directory:
            store = ReviewStore(Path(directory) / "reviews.sqlite")
            store.start("another-task", load("annual-question.json"))
            claim = load("correct-year.json")
            claim["citation"]["cell_id"] = "unknown-cell"
            ticket = store.submit("another-task", 0, claim)
            review = asyncio.run(ask(reviewer_for(load("apple.json")), ticket))
            self.assertEqual(apply_verdict(store, review)["effect"], "revise")
            researcher = Agent("researcher", config=RuleConfig(research))
            corrected = asyncio.run(correct_period(store, researcher))
            self.assertEqual(corrected["published"], load("correct-year.json"))
            self.assertEqual(store.revision_page(), [{"ticket": ticket, "feedback": ["cell_not_found"]}])
