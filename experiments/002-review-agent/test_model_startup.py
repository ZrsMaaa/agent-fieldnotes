"""Run the Apple CLI from partially initialized databases using recorded replies."""

import asyncio
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from model_handoff import create_trial_database, fixture, run
from review_store import ReviewStore


class ModelStartupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.record = json.loads(Path(__file__).with_name("model-handoff.json").read_bytes())
        self.task = "apple-annual-sales"
        self.gateway = self.enterContext(patch("model_handoff.completion", side_effect=self.recorded_reply))

    def recorded_reply(self, model, role, payload):
        for call in self.record["calls"]:
            if call["role"] == role and call["request"] == payload:
                return {"model": model, "answer": call["answer"]}
        self.fail(f"Unexpected {role} request during startup recovery")

    def invoke(self, database, *, resume=True):
        args = Namespace(live=True, resume=resume, database=database, model=self.record["requested_model"],
                         retry_attempt=None, record=database.with_suffix(".json"))
        asyncio.run(run(args))

    def test_resume_before_or_just_after_first_draft_keeps_the_three_revision_trial(self):
        for first_draft in (False, True):
            with self.subTest(first_draft=first_draft):
                path = self.root / f"started-{first_draft}.sqlite"
                store = ReviewStore(path)
                store.start(self.task, fixture("annual-question.json"))
                if first_draft:
                    store.submit(self.task, 0, fixture("correct-year.json"))
                self.gateway.reset_mock()
                self.invoke(path)
                roles = [call.args[1] for call in self.gateway.call_args_list]
                self.assertEqual(roles.count("researcher"), 1)
                self.assertEqual(store.result(self.task), self.record["result"]["final"])
                self.gateway.reset_mock()
                self.invoke(path)
                self.gateway.assert_not_called()

    def test_resume_rejects_unrecognized_files_without_mutating_them(self):
        empty = self.root / "empty.sqlite"
        empty.touch()
        foreign = self.root / "accounts.sqlite"
        with closing(sqlite3.connect(foreign)) as db, db:
            db.execute("CREATE TABLE invoices (amount INTEGER)")
            db.execute("INSERT INTO invoices VALUES (21)")
        other_year = self.root / "other-year.sqlite"
        ReviewStore(other_year).start(self.task, {**fixture("annual-question.json"), "fiscal_year": 2023})
        for path in (empty, foreign, other_year):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                with self.assertRaises(ValueError):
                    self.invoke(path)
                self.assertEqual(path.read_bytes(), original)
                self.gateway.assert_not_called()

    def test_published_first_draft_already_contains_its_original_evidence(self):
        path = self.root / "seeded.sqlite"
        create_trial_database(path)

        def missing_table(name):
            if name == "apple.json":
                raise FileNotFoundError(name)
            return fixture(name)

        with patch("model_handoff.fixture", side_effect=missing_table):
            self.invoke(path)
        self.assertEqual(ReviewStore(path).result(self.task), self.record["result"]["final"])

    def test_legacy_startup_does_not_bind_a_changed_checkout_table(self):
        changed = fixture("apple.json")
        changed["cells"][0]["amount"] = "0"
        for first_draft in (False, True):
            with self.subTest(first_draft=first_draft):
                path = self.root / f"drift-{first_draft}.sqlite"
                store = ReviewStore(path)
                store.start(self.task, fixture("annual-question.json"))
                if first_draft:
                    store.submit(self.task, 0, fixture("correct-year.json"))
                before = store.result(self.task)
                with patch("model_handoff.fixture", side_effect=lambda n: changed if n == "apple.json" else fixture(n)):
                    with self.assertRaisesRegex(ValueError, "original evidence"):
                        self.invoke(path)
                self.assertEqual(store.result(self.task), before)
                self.gateway.assert_not_called()

    def test_legacy_unexpected_first_draft_needs_recorded_evidence(self):
        path = self.root / "different-first.sqlite"
        store = ReviewStore(path)
        store.start(self.task, fixture("annual-question.json"))
        store.submit(self.task, 0, fixture("quarter-answer.json"))
        before = store.result(self.task)
        with self.assertRaisesRegex(ValueError, "no original evidence"):
            self.invoke(path)
        self.gateway.assert_not_called()
        self.assertEqual(store.result(self.task), before)

    def test_two_concurrent_starts_only_dispatch_one_trial(self):
        path = self.root / "race.sqlite"
        ready = Barrier(2)
        loser_finished = Event()

        def reply_after_competition(*args):
            self.assertTrue(loser_finished.wait(timeout=10))
            return self.recorded_reply(*args)

        self.gateway.side_effect = reply_after_competition

        def start():
            ready.wait(timeout=10)
            try:
                self.invoke(path, resume=False)
            except FileExistsError:
                loser_finished.set()
                return "exists"
            return "published"

        with ThreadPoolExecutor(max_workers=2) as workers:
            attempts = [workers.submit(start) for _ in range(2)]
        self.assertCountEqual([attempt.result() for attempt in attempts], ["published", "exists"])
        self.assertEqual(self.gateway.call_count, 4)
        self.assertEqual(ReviewStore(path).result(self.task), self.record["result"]["final"])
