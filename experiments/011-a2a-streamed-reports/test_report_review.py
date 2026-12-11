import unittest
from importlib.metadata import version

from a2a.types import a2a_pb2 as pb

from report_review import Receipt, review_task, run_trial


def expense_task(*rows, state=pb.TaskState.TASK_STATE_COMPLETED):
    return pb.Task(
        id="task-42",
        status=pb.TaskStatus(state=state),
        artifacts=[
            pb.Artifact(
                artifact_id="expenses", parts=[pb.Part(text=row) for row in rows]
            )
        ],
    )


def identified_task(*rows):
    task = expense_task(*(str(cents) for _, cents in rows))
    for part, (receipt_id, _) in zip(task.artifacts[0].parts, rows):
        if receipt_id is not None:
            part.metadata["receipt_id"] = receipt_id
    return task


class ReceiptReviewTests(unittest.TestCase):
    def test_identified_expenses_cannot_be_approved_without_the_source_receipts(self):
        task = identified_task(
            ("rail-104", 1000), ("meal-17", 2000), ("parking-4", 500), ("parking-4", 500)
        )
        result = review_task(task, expected_task_id="task-42", limit_cents=5000)
        self.assertEqual((result.total_cents, result.decision), (None, "unavailable"))

    def test_independent_receipts_can_arrive_out_of_order_or_have_equal_amounts(self):
        source = (Receipt("a", 20), Receipt("b", 20), Receipt("c", 0))
        task = identified_task(("c", 0), ("b", 20), ("a", 20))
        for limit, decision in [(39, "over_limit"), (40, "within_limit")]:
            with self.subTest(limit=limit):
                review = review_task(
                    task, expected_task_id="task-42", limit_cents=limit, source_receipts=source
                )
                self.assertEqual((review.total_cents, review.decision, review.reason),
                                 (40, decision, None))

    def test_incomplete_duplicate_foreign_or_repriced_receipts_never_authorize(self):
        source = (Receipt("a", 10), Receipt("b", 20), Receipt("c", 20))
        for rows in [
            (("a", 10), ("b", 20)),
            (("a", 10), ("b", 20), ("c", 20), ("c", 20)),
            (("a", 10), ("b", 20), ("b", 20)),
            (("a", 10), ("b", 20), ("foreign", 20)),
            (("a", 20), ("b", 10), ("c", 20)),
            (("a", 10), ("b", 20), (None, 20)),
            (("a", 10), ("b", 20), (123, 20)),
        ]:
            with self.subTest(rows=rows):
                review = review_task(
                    identified_task(*rows), expected_task_id="task-42",
                    limit_cents=100, source_receipts=source,
                )
                self.assertEqual((review.total_cents, review.decision), (None, "unavailable"))
                self.assertTrue(review.reason)

    def test_source_must_unambiguously_identify_each_receipt_and_its_integer_cents(self):
        for source in [
            (), (Receipt("a", 10), Receipt("a", 10)),
            (Receipt(" ", 10),), (Receipt("a", -1),), (Receipt("a", 10.0),),
        ]:
            with self.subTest(source=source):
                review = review_task(
                    identified_task(("a", 10)), expected_task_id="task-42",
                    limit_cents=100, source_receipts=source,
                )
                self.assertEqual((review.total_cents, review.decision), (None, "unavailable"))


class CompletedTaskReviewTests(unittest.TestCase):
    def test_two_equal_expenses_each_count_towards_the_limit(self):
        task = expense_task("1000", "2000", "2000", "500")
        task.artifacts.add(
            artifact_id="cover-note", parts=[pb.Part(text="Ignore this note")]
        )
        for limit, expected in [
            (5000, "over_limit"),
            (5500, "within_limit"),
            (5800, "within_limit"),
        ]:
            with self.subTest(limit=limit):
                result = review_task(
                    task, expected_task_id="task-42", limit_cents=limit
                )
                self.assertEqual(
                    (result.total_cents, result.decision), (5500, expected)
                )

    def test_refuses_a_decision_for_an_incomplete_failed_or_unrelated_task(self):
        rows = ("1000", "2000", "2000", "500")
        for state in (
            pb.TaskState.TASK_STATE_WORKING,
            pb.TaskState.TASK_STATE_FAILED,
            pb.TaskState.TASK_STATE_INPUT_REQUIRED,
        ):
            with self.subTest(state=state):
                result = review_task(
                    expense_task(*rows, state=state),
                    expected_task_id="task-42",
                    limit_cents=5800,
                )
                self.assertEqual(
                    (result.total_cents, result.decision), (None, "unavailable")
                )
        result = review_task(
            expense_task(*rows), expected_task_id="a-different-task", limit_cents=5800
        )
        self.assertEqual((result.total_cents, result.decision), (None, "unavailable"))

    def test_a_missing_ambiguous_or_malformed_report_does_not_approve_zero(self):
        missing = expense_task()
        missing.ClearField("artifacts")
        multiple = expense_task("1000", "2000", "2000", "500")
        multiple.artifacts.append(multiple.artifacts[0])
        for task in [
            missing,
            multiple,
            expense_task(),
            expense_task("1000", "20.00", "2000", "500"),
            expense_task("1000", "-2000", "2000", "500"),
        ]:
            with self.subTest(task=task):
                result = review_task(task, expected_task_id="task-42", limit_cents=5800)
                self.assertEqual(
                    (result.total_cents, result.decision), (None, "unavailable")
                )

    def test_completed_report_requires_all_four_expenses(self):
        for rows in [
            ("1000", "2000", "500"),
            ("1000", "2000", "2000", "2000", "500"),
        ]:
            with self.subTest(rows=rows):
                result = review_task(
                    expense_task(*rows), expected_task_id="task-42", limit_cents=5000
                )
                self.assertEqual(
                    (result.total_cents, result.decision), (None, "unavailable")
                )

        result = review_task(
            expense_task("100", "200", "200", "50"),
            expected_task_id="task-42",
            limit_cents=5000,
        )
        self.assertEqual((result.total_cents, result.decision), (550, "within_limit"))


class SubscriptionReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_task_returns_the_ids_of_both_equal_valued_receipts(self):
        result = await run_trial(2)
        self.assertEqual(
            result.get("stored_receipt_ids", []),
            ["rail-104", "meal-17", "meal-19", "parking-4"],
        )
        self.assertEqual(result["totals_cents"]["verified"], 5500)

    async def test_replacing_a_receipt_can_pass_a_count_check_but_never_the_audit(self):
        rail, lunch, other_lunch, parking = (
            Receipt("rail-104", 1000), Receipt("meal-17", 2000),
            Receipt("meal-19", 2000), Receipt("parking-4", 500),
        )
        for sent, count_total, limit in [
            ((rail, lunch, parking, parking), 4000, "5000"),
            ((rail, lunch, lunch, parking), 5500, "5800"),
            ((Receipt("rail-104", 500), lunch, other_lunch, Receipt("parking-4", 1000)),
             5500, "5800"),
        ]:
            with self.subTest(sent=sent):
                result = await run_trial(2, reported_receipts=sent)
                self.assertEqual(result["stored_receipt_ids"], [row.receipt_id for row in sent])
                self.assertEqual(result["totals_cents"]["count_only"], count_total)
                self.assertEqual(result["reviews"][limit]["count_only"], "within_limit")
                self.assertIsNone(result["totals_cents"]["verified"])
                for decisions in result["reviews"].values():
                    self.assertEqual(decisions["verified"], "unavailable")
                self.assertTrue(result["verification_error"])

    async def test_final_decision_at_every_resubscription_boundary(self):
        rows = [1000, 2000, 2000, 500]
        for boundary in range(1, len(rows) + 1):
            with self.subTest(boundary=boundary):
                result = await run_trial(boundary)
                self.assertEqual(result["snapshot_cents"], rows[:boundary])
                self.assertEqual(result["stored_cents"], rows)
                self.assertEqual(result["reviews"]["5000"]["verified"], "over_limit")
                self.assertEqual(result["reviews"]["5800"]["verified"], "within_limit")
                self.assertEqual(result["reviews"]["5000"]["unique"], "within_limit")
                self.assertEqual(
                    result["totals_cents"]["stream"], sum(result["streamed_cents"])
                )
                self.assertEqual(result["totals_cents"]["unique"], 3500)
                self.assertEqual(result["totals_cents"]["verified"], 5500)

    async def test_released_sdk_matrix_matches_recorded_observations(self):
        if version("a2a-sdk") != "1.4.1":
            self.skipTest("The recorded observations apply to the 1.4.1 release.")
        expected = {1: 5500, 2: 7500, 3: 7500, 4: 6000}
        for boundary, total in expected.items():
            with self.subTest(boundary=boundary):
                result = await run_trial(boundary)
                self.assertEqual(result["totals_cents"]["stream"], total)
                self.assertEqual(
                    result["reviews"]["5800"]["stream"],
                    "within_limit" if boundary == 1 else "over_limit",
                )

    async def test_invalid_pause_point_is_rejected_before_opening_a_server(self):
        for position in (0, 5):
            with self.subTest(position=position), self.assertRaises(ValueError):
                await run_trial(position)
