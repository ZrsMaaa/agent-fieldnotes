import asyncio
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from model_handoff import revise_returned, trial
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

    def start_returned_model_draft(self):
        recorded, = [call for call in self.record["calls"] if call["role"] == "researcher"]
        request = recorded["request"]
        self.store.start("apple", request["target"])
        first = self.store.submit("apple", 0, request["previous"])
        self.store.decide(first, "revise", feedback=request["feedback"])
        return recorded

    def test_two_workers_send_one_research_request_while_the_first_is_in_flight(self):
        recorded = self.start_returned_model_draft()
        request = recorded["request"]
        attempted = []

        async def race():
            started, finish = asyncio.Event(), asyncio.Event()

            async def replay(role, payload):
                attempted.append((role, payload))
                started.set()
                await finish.wait()
                return recorded["answer"]

            winner = asyncio.create_task(revise_returned(self.store, "apple", 1, request["table"], replay))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                other = ReviewStore(self.store.path)
                skipped = await asyncio.wait_for(
                    revise_returned(other, "apple", 1, request["table"], replay), timeout=5)
                self.assertIsNone(skipped)
                self.assertEqual(other.result("apple")["revision"], 1)
            finally:
                finish.set()
                ticket = await winner
            return ticket

        ticket = asyncio.run(race())
        self.assertEqual(attempted, [("researcher", request)])
        self.assertEqual(ticket["revision"], 2)
        self.assertEqual(ticket["candidate"], recorded["answer"])
        self.assertEqual(self.store.pending_page(), [ticket])

    def test_failed_model_request_keeps_the_returned_draft_for_takeover(self):
        recorded = self.start_returned_model_draft()
        request = recorded["request"]

        async def unavailable(role, payload):
            self.assertEqual((role, payload), ("researcher", request))
            raise TimeoutError("model unavailable")

        async def replay(role, payload):
            self.assertEqual((role, payload), ("researcher", request))
            return recorded["answer"]

        with patch("review_store.time.time_ns", return_value=0):
            with self.assertRaises(TimeoutError):
                asyncio.run(revise_returned(self.store, "apple", 1, request["table"], unavailable, ttl_seconds=1))
        self.assertEqual(self.store.result("apple")["revision"], 1)
        self.assertEqual(self.store.revision_request("apple")["feedback"], request["feedback"])
        with patch("review_store.time.time_ns", return_value=1_000_000_000):
            ticket = asyncio.run(revise_returned(ReviewStore(self.store.path), "apple", 1, request["table"], replay))
        self.assertEqual(ticket["candidate"], recorded["answer"])
        self.assertEqual(self.store.pending_page(), [ticket])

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
    def test_delayed_agent_response_survives_its_initial_lease(self):
        from ag2 import Agent
        from reliable_handoff import RuleConfig, correct_period, load, research

        class DelayedAgent:
            def __init__(self):
                self.agent = Agent("researcher", config=RuleConfig(research))
                self.repairs = 0

            async def ask(self, raw):
                if json.loads(raw).get("feedback"):
                    self.repairs += 1
                    await asyncio.sleep(1.4)
                return await self.agent.ask(raw)

        with TemporaryDirectory() as directory:
            researcher = DelayedAgent()
            corrected = asyncio.run(correct_period(ReviewStore(Path(directory) / "reviews.sqlite"),
                                                   researcher, ttl_seconds=1, timeout_seconds=12))
        self.assertEqual(researcher.repairs, 1)
        self.assertEqual(corrected["published"], load("correct-year.json"))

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
