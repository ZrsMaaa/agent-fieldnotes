"""Exercise generation and retry decisions through two independent journal clients."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from model_call_journal import ModelCallJournal, UncertainModelCall


class ModelCallJournalTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "calls.sqlite"
        self.first = ModelCallJournal(path)
        self.second = ModelCallJournal(path)
        self.request = {"model": "local", "messages": [{"role": "user", "content": "全年营收"}]}

    def competing_attempt(self, retry_attempt=None):
        ready = Barrier(2)

        def begin(journal):
            ready.wait(timeout=10)
            try:
                return journal.begin("A", 1, self.request, retry_attempt=retry_attempt)
            except UncertainModelCall as error:
                return error

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(begin, (self.first, self.second)))
        grants = [result for result in results if isinstance(result, tuple)]
        pending = [result for result in results if isinstance(result, UncertainModelCall)]
        self.assertEqual((len(grants), len(pending)), (1, 1))
        attempt, answer = grants[0]
        self.assertIsInstance(attempt, str)
        self.assertTrue(attempt)
        self.assertIsNone(answer)
        self.assertEqual(pending[0].attempt, attempt)
        return attempt

    def test_parallel_dispatch_and_explicit_retry_each_grant_one_attempt(self):
        original = self.competing_attempt()
        current = self.competing_attempt(retry_attempt=original)
        self.assertNotEqual(current, original)
        with self.assertRaises(ValueError):
            self.first.complete("A", 1, original, {"source": "late"})
        with self.assertRaises(UncertainModelCall) as pending:
            self.first.begin("A", 1, self.request)
        self.assertEqual(pending.exception.attempt, current)
        answer = {"source": "retry", "values": [0, None, {"issuer": "苹果"}]}
        self.assertIsNone(self.second.complete("A", 1, current, answer))
        self.assertIsNone(self.first.complete("A", 1, current, answer))
        for attempt in (original, current):
            with self.subTest(attempt=attempt), self.assertRaises(ValueError):
                self.first.complete("A", 1, attempt, {"source": "different"})
        self.assertEqual(self.first.begin("A", 1, self.request), (None, answer))
        self.assertEqual(self.second.begin("A", 1, self.request, retry_attempt=original), (None, answer))

    def test_each_task_and_revision_keeps_its_own_answer(self):
        keys = (("A", 1), ("A", 2), ("B", 1))
        with self.assertRaises(ValueError):
            self.first.begin("B", 1, self.request, retry_attempt="never-issued")
        for task, revision in keys:
            attempt, cached = self.first.begin(task, revision, self.request)
            self.assertIsNone(cached)
            self.second.complete(task, revision, attempt, {"task": task, "revision": revision})
        for task, revision in keys:
            self.assertEqual(self.second.begin(task, revision, self.request),
                             (None, {"task": task, "revision": revision}))

    def test_changed_request_cannot_retry_or_recover_another_answer(self):
        attempt, _ = self.first.begin("A", 1, self.request)
        changed = {**self.request, "messages": [{"role": "user", "content": "季度营收"}]}
        with self.assertRaises(ValueError):
            self.second.begin("A", 1, changed, retry_attempt=attempt)
        answer = {"amount": "391.035"}
        self.first.complete("A", 1, attempt, answer)
        for other in (changed, {**self.request, "model": "other"}):
            with self.subTest(request=other), self.assertRaises(ValueError):
                self.second.begin("A", 1, other)
        reordered = {"messages": self.request["messages"], "model": "local"}
        self.assertEqual(self.second.begin("A", 1, reordered), (None, answer))
