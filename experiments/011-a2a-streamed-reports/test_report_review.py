import unittest
from importlib.metadata import version

from a2a.types import a2a_pb2 as pb

from report_review import review_task, run_trial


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
