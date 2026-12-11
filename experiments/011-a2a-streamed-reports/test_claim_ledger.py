import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from a2a.types import a2a_pb2 as pb

from claim_ledger import book_claim, ledger_totals
from report_review import REPORT_ID, SOURCE_RECEIPTS, Receipt


def expense_task(task_id, receipts=SOURCE_RECEIPTS):
    parts = [
        pb.Part(text=str(receipt.cents), metadata={"receipt_id": receipt.receipt_id})
        for receipt in receipts
    ]
    return pb.Task(
        id=task_id,
        status=pb.TaskStatus(state=pb.TaskState.TASK_STATE_COMPLETED),
        artifacts=[pb.Artifact(artifact_id=REPORT_ID, parts=parts)],
    )


class ClaimLedgerTests(unittest.TestCase):
    def setUp(self):
        self.db_path = Path(self.enterContext(TemporaryDirectory())) / "claims.sqlite"

    def book(self, claim_id, task, *, source=SOURCE_RECEIPTS, expected_id=None, limit=5500):
        return book_claim(
            self.db_path, claim_id, task,
            expected_task_id=task.id if expected_id is None else expected_id,
            limit_cents=limit, source_receipts=source,
        )

    def test_books_both_equal_meals_at_the_limit_and_persists_the_total(self):
        self.assertEqual(ledger_totals(self.db_path), (0, 0))
        self.assertEqual(self.book("claim-a", expense_task("task-1")), "booked")
        self.assertEqual(ledger_totals(self.db_path), (1, 5500))

    def test_retry_with_a_new_task_and_reordered_rows_preserves_the_booking(self):
        self.assertEqual(self.book("claim-a", expense_task("task-1")), "booked")
        retry = expense_task("task-2", SOURCE_RECEIPTS[::-1])
        retry.artifacts[0].parts[0].text = "0500"
        reordered_source = SOURCE_RECEIPTS[1:] + SOURCE_RECEIPTS[:1]
        for _ in range(2):
            self.assertEqual(self.book("claim-a", retry, source=reordered_source), "already_booked")
        self.assertEqual(ledger_totals(self.db_path), (1, 5500))

    def test_a_single_pass_source_uses_the_same_receipts_for_review_and_booking(self):
        self.assertEqual(
            self.book("claim-a", expense_task("task-1"), source=reversed(SOURCE_RECEIPTS)),
            "booked",
        )
        self.assertEqual(ledger_totals(self.db_path), (1, 5500))

    def test_integer_cents_remain_exact_for_a_large_receipt_and_ledger_total(self):
        amount = 2**63 + 1
        source = (Receipt("large", amount),)
        task = expense_task("big", source)
        self.assertEqual(self.book("big", task, source=source, limit=amount), "booked")
        self.assertEqual(self.book("big", task, source=source, limit=amount), "already_booked")
        self.book("normal", expense_task("ordinary"))
        self.assertEqual(ledger_totals(self.db_path), (2, amount + 5500))

    def test_rejects_unreviewable_over_limit_or_unidentified_claims(self):
        working = expense_task("task-working")
        working.status.state = pb.TaskState.TASK_STATE_WORKING
        amount_only = expense_task("legacy")
        for part in amount_only.artifacts[0].parts:
            part.ClearField("metadata")
        valid = expense_task("task-ok")
        for label, claim_id, task, options in [
            ("blank claim ID", " ", valid, {}),
            ("wrong task ID", "claim-a", valid, {"expected_id": "other"}),
            ("unfinished task", "claim-a", working, {}),
            ("substituted receipt", "claim-a", expense_task("dup", (SOURCE_RECEIPTS[0],) * 4), {}),
            ("over limit", "claim-a", valid, {"limit": 5000}),
            ("missing review limit", "claim-a", valid, {"limit": float("nan")}),
            ("empty source", "claim-a", valid, {"source": ()}),
            ("legacy report with source", "claim-a", amount_only, {}),
            ("legacy report without source", "claim-a", amount_only, {"source": None}),
        ]:
            with self.subTest(label=label):
                with self.assertRaises(ValueError) as error:
                    self.book(claim_id, task, **options)
                self.assertTrue(str(error.exception))
        self.assertEqual(ledger_totals(self.db_path), (0, 0))

    def test_reviews_the_current_attempt_even_after_a_claim_was_booked(self):
        self.book("claim-a", expense_task("task-1"))
        with self.assertRaises(ValueError):
            self.book("claim-a", expense_task("task-2"), limit=5000)
        self.assertEqual(ledger_totals(self.db_path), (1, 5500))

    def test_same_claim_with_a_changed_receipt_or_amount_conflicts_at_the_same_total(self):
        self.book("claim-a", expense_task("task-1"))
        rail, meal_a, meal_b, parking = SOURCE_RECEIPTS
        for changed in [
            (rail, meal_a, Receipt("meal-20", 2000), parking),
            (Receipt(rail.receipt_id, 500), meal_a, meal_b, Receipt(parking.receipt_id, 1000)),
            (Receipt("replacement", 5500),),
        ]:
            with self.subTest(source=changed), self.assertRaisesRegex(ValueError, "claim-a"):
                self.book("claim-a", expense_task("task-2", changed), source=changed)
        self.assertEqual(ledger_totals(self.db_path), (1, 5500))

    def test_overlapping_claim_rolls_back_and_leaves_its_other_receipt_available(self):
        first = (Receipt("meal-17", 2000),)
        other = (Receipt("lunch-42", 2000),)
        self.book("claim-a", expense_task("first", first), source=first)
        overlap = other + first
        with self.assertRaisesRegex(ValueError, "meal-17"):
            self.book("claim-b", expense_task("overlap", overlap), source=overlap)
        self.assertEqual(ledger_totals(self.db_path), (1, 2000))
        self.assertEqual(self.book("claim-b", expense_task("second", other), source=other), "booked")
        self.assertEqual(ledger_totals(self.db_path), (2, 4000))

    def test_two_concurrent_tasks_book_one_claim_once(self):
        gate = Barrier(2, timeout=10)

        def attempt(task_id):
            task = expense_task(task_id)
            gate.wait()
            return self.book("claim-a", task)

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(attempt, ("task-1", "task-2")))
        self.assertCountEqual(outcomes, ["booked", "already_booked"])
        self.assertEqual(ledger_totals(self.db_path), (1, 5500))
