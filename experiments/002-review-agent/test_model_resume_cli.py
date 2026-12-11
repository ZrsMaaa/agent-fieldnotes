"""Exercise the live CLI's restart paths without contacting a model provider."""

import asyncio
from argparse import Namespace
from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from model_call_journal import UncertainModelCall
from model_handoff import fixture, run
from review_store import ReviewStore


def missing_apple_table(name):
    if name == "apple.json":
        raise FileNotFoundError(name)
    return fixture(name)


class ModelResumeCliTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "review.sqlite"
        self.task = "apple-annual-sales"
        self.model = "test-model"
        self.record = directory / "observation.json"
        self.gateway = self.enterContext(patch("model_handoff.completion"))
        self.approval = self.reply({"decision": "accept", "feedback": "OK"})

    def reply(self, answer):
        return {"model": self.model, "answer": answer}

    def invoke(self, **options):
        arguments = dict(live=True, resume=False, model=self.model, retry_attempt=None,
                         database=self.database, record=self.record)
        arguments.update(options)
        with redirect_stdout(StringIO()) as output:
            asyncio.run(run(Namespace(**arguments)))
        return json.loads(output.getvalue())

    def test_lost_researcher_response_requires_explicit_retry(self):
        annual = fixture("correct-year.json")
        self.gateway.side_effect = [self.approval, self.approval, ConnectionError("response lost"),
                                    self.reply(annual), self.approval]
        with patch("time.time_ns", return_value=0) as clock:
            with self.assertRaises(ConnectionError):
                self.invoke()
            clock.return_value = 120_000_000_000
            with self.assertRaises(UncertainModelCall) as pending:
                self.invoke(resume=True)
            self.assertEqual(self.gateway.call_count, 3)
            recovered = self.invoke(resume=True, retry_attempt=pending.exception.attempt)
            self.assertEqual((recovered["revision"], recovered["published"]), (3, annual))
            self.assertEqual(self.invoke(resume=True), recovered)
        roles = [call.args[1] for call in self.gateway.call_args_list]
        self.assertEqual(roles, ["reviewer", "reviewer", "researcher", "researcher", "reviewer"])
        self.assertEqual(self.gateway.call_args_list[2], self.gateway.call_args_list[3])

    def test_pending_wrong_answer_goes_back_to_reviewer_without_new_research(self):
        self.gateway.side_effect = [self.approval, self.approval, self.reply(fixture("quarter-answer.json")),
                                    ConnectionError("reviewer unavailable"), self.approval]
        with self.assertRaises(ConnectionError):
            self.invoke()
        store = ReviewStore(self.database)
        self.assertEqual(store.pending(self.task)["revision"], 3)
        with self.assertRaises(SystemExit):
            self.invoke(resume=True)
        self.assertEqual(self.gateway.call_count, 5)
        self.assertEqual(self.gateway.call_args_list[-1], self.gateway.call_args_list[-2])
        self.assertEqual(self.gateway.call_args.args[1], "reviewer")
        self.assertIsNone(store.result(self.task)["published"])
        self.assertIn("target.period", store.revision_request(self.task)["feedback"])

    def test_pending_answer_is_reviewed_against_original_evidence_after_restart(self):
        original = fixture("apple.json")
        changed = fixture("apple.json")
        next(cell for cell in changed["cells"] if cell["id"] == "net-sales-3")["amount"] = "400000"
        candidate = {**fixture("correct-year.json"), "amount": "400.000"}
        self.gateway.side_effect = [self.approval, self.approval, self.reply(candidate),
                                    ConnectionError("review interrupted"), self.approval]
        with self.assertRaises(ConnectionError):
            self.invoke()
        with patch("model_handoff.fixture", side_effect=lambda n: changed if n == "apple.json" else fixture(n)):
            with self.assertRaises(SystemExit):
                self.invoke(resume=True)
        self.assertEqual(self.gateway.call_args.args[2]["table"], original)
        self.assertIsNone(ReviewStore(self.database).result(self.task)["published"])

    def test_old_database_recovers_evidence_from_recorded_researcher_request(self):
        self.gateway.side_effect = [self.approval, self.approval, self.reply(fixture("correct-year.json")),
                                    ConnectionError("review interrupted"), self.approval]
        with self.assertRaises(ConnectionError):
            self.invoke()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DROP TABLE IF EXISTS model_task_evidence")
        with patch("model_handoff.fixture", side_effect=missing_apple_table):
            result = self.invoke(resume=True)
        self.assertEqual(result["published"], fixture("correct-year.json"))

    def test_resume_before_research_uses_evidence_saved_at_start(self):
        original = fixture("apple.json")
        researcher = self.reply(fixture("correct-year.json"))
        self.gateway.side_effect = [ConnectionError("first review interrupted"), self.approval, researcher, self.approval]
        with self.assertRaises(ConnectionError):
            self.invoke()
        with patch("model_handoff.fixture", side_effect=missing_apple_table):
            recovered = self.invoke(resume=True)
        self.assertEqual(recovered["published"], researcher["answer"])
        self.assertTrue(all(call.args[2]["table"] == original for call in self.gateway.call_args_list))
        self.assertIn("target.period", self.gateway.call_args_list[2].args[2]["feedback"])

    def test_old_pending_review_without_any_saved_evidence_stops_before_gateway(self):
        self.gateway.side_effect = ConnectionError("first review interrupted")
        with self.assertRaises(ConnectionError):
            self.invoke()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DROP TABLE model_task_evidence")
        with self.assertRaisesRegex(ValueError, "no original evidence"):
            self.invoke(resume=True)
        self.assertEqual(self.gateway.call_count, 1)
        self.assertIsNone(ReviewStore(self.database).result(self.task)["published"])

    def test_offline_cli_replays_the_published_observation(self):
        record = Path(__file__).with_name("model-handoff.json")
        result = self.invoke(live=False, database=None, record=record)
        self.assertEqual(result, json.loads(record.read_bytes())["result"])
        self.gateway.assert_not_called()

    def test_older_offline_record_without_model_metadata_still_replays(self):
        record = json.loads(Path(__file__).with_name("model-handoff.json").read_bytes())
        del record["requested_model"]
        self.record.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(self.invoke(live=False, database=None), record["result"])
        self.gateway.assert_not_called()

    def test_live_run_leaves_a_database_next_to_the_record_after_failure(self):
        self.gateway.side_effect = ConnectionError("connection lost")
        with self.assertRaises(ConnectionError):
            self.invoke(database=None)
        database = self.record.with_name(self.record.name + ".sqlite")
        self.assertTrue(database.is_file())
        self.assertFalse(self.record.exists())
        with self.assertRaises(FileExistsError):
            self.invoke(database=None)
        self.assertIsNotNone(ReviewStore(database).pending(self.task))
