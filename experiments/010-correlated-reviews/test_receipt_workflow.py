import asyncio
from contextlib import closing
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from receipt_store import ReviewReceipts
from review_join import AmountReview, BeginReviews, Boundary, PeriodReview, ReviewWorkflow, replay, review_draft


def run_cli(command, database, *arguments):
    cli = Path(__file__).with_name("receipt_cli.py")
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(cli), command, str(database), *arguments],
        capture_output=True, encoding="utf-8", timeout=30,
    )


class ReceiptWorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(directory) / "reviews.sqlite"

    async def test_initial_reviews_are_committed_at_the_restart_boundary(self):
        amount, period = review_draft("apple", 1, "wrong-period.json")
        workflow = ReviewWorkflow(receipt_db=self.database)
        handler = workflow.run(start_event=BeginReviews(initial=[amount, period]))
        try:
            marker = await asyncio.wait_for(anext(handler.stream_events()), timeout=10)
            self.assertIsInstance(marker, Boundary)
            self.assertEqual(ReviewReceipts(self.database, create=False).status(), [
                {"task_id": "apple", "revision": 1, "digest": amount.digest,
                 "amount": [True], "period": [False], "status": "revise"},
            ])
        finally:
            await handler.cancel_run()

    async def test_redelivery_before_and_after_context_restore(self):
        amount = AmountReview(task_id="apple", revision=1, passed=True)
        period = PeriodReview(task_id="apple", revision=1, passed=False)

        rows = await replay(
            [amount, amount, period, amount], restart_at=3, receipt_db=self.database,
        )

        self.assertEqual(rows, [
            {"task_id": "apple", "revision": 1, "amount": [True], "period": [False], "status": "revise"},
        ])

    async def test_fresh_workflow_reports_prior_receipts_and_late_conflict(self):
        amount = AmountReview(task_id="apple", revision=1, passed=True)
        period = PeriodReview(task_id="apple", revision=1, passed=True)
        other = PeriodReview(task_id="pear", revision=1, passed=False)

        initial = await replay([other, amount, period], receipt_db=self.database)
        self.assertEqual(initial, [
            {"task_id": "apple", "revision": 1, "amount": [True], "period": [True], "status": "publish"},
            {"task_id": "pear", "revision": 1, "amount": [], "period": [False], "status": "pending"},
        ])

        changed = await replay([amount.model_copy(update={"passed": False})], receipt_db=self.database)
        self.assertEqual(changed, [
            {"task_id": "apple", "revision": 1, "amount": [False, True], "period": [True], "status": "conflict"},
            {"task_id": "pear", "revision": 1, "amount": [], "period": [False], "status": "pending"},
        ])

    def test_shared_buffer_rejects_receipt_database(self):
        with self.assertRaises(ValueError):
            ReviewWorkflow(shared_buffer=True, receipt_db=self.database)
        self.assertFalse(self.database.exists())

    async def test_submit_waits_for_a_locked_receipt_instead_of_timing_out(self):
        await replay([], receipt_db=self.database)
        amount = AmountReview(task_id="locked", revision=1, passed=True)
        with closing(sqlite3.connect(self.database)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            # The in-memory demo expires at 10 seconds. SQLite permits a longer wait.
            release = asyncio.get_running_loop().call_later(11, writer.rollback)
            try:
                rows = await asyncio.wait_for(replay([amount], receipt_db=self.database), timeout=25)
            finally:
                release.cancel()
        self.assertEqual(rows, [
            {"task_id": "locked", "revision": 1, "amount": [True], "period": [], "status": "pending"},
        ])

    def test_submit_and_status_cli_share_receipts_across_processes(self):
        pending = [{"task_id": "apple", "revision": 2, "amount": [True], "period": [], "status": "pending"}]
        revised = [{"task_id": "apple", "revision": 2, "amount": [True], "period": [False], "status": "revise"}]
        for command, arguments, expected in [
            ("submit", ["apple", "2", "amount", "pass"], pending),
            ("submit", ["apple", "2", "period", "fail"], revised),
            ("status", [], revised),
        ]:
            with self.subTest(command=command, arguments=arguments):
                process = run_cli(command, self.database, *arguments)
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertEqual(json.loads(process.stdout), expected)

    def test_cli_reports_inaccessible_database_paths(self):
        missing_parent = self.database.parent / "missing" / "reviews.sqlite"
        for command, database, arguments in [
            ("status", self.database, []),
            ("submit", missing_parent, ["apple", "1", "amount", "pass"]),
        ]:
            with self.subTest(command=command):
                process = run_cli(command, database, *arguments)
                self.assertEqual(process.returncode, 2)
                self.assertIn(str(database), process.stderr)
                self.assertFalse(database.exists())


if __name__ == "__main__":
    unittest.main()
