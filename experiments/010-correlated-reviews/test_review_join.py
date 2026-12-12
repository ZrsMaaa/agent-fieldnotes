import itertools
import unittest

from review_join import replay, review_draft


ANNUAL = "apple-annual-sales"


class ReviewJoinTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.amount1, self.period1 = review_draft(ANNUAL, 1, "wrong-period.json")
        self.amount2, self.period2 = review_draft(ANNUAL, 2, "correct-year.json")
        self.crossed = [self.amount1, self.period2, self.amount2, self.period1]

    def assert_decisions(self, results, expected):
        self.assertEqual(len(results), len(expected))
        for row in results:
            self.assertEqual(row["amount_review"], row["period_review"])
            self.assertEqual(row["amount_digest"], row["period_digest"])
        self.assertEqual(
            {tuple(row["amount_review"]): row["decision"] for row in results},
            expected,
        )

    async def test_shared_buffer_can_publish_the_quarterly_figure(self):
        results = await replay(self.crossed, shared_buffer=True)
        self.assertEqual(results, [
            {"amount_review": [ANNUAL, 1], "period_review": [ANNUAL, 2], "decision": "publish",
             "amount_digest": self.amount1.digest, "period_digest": self.period2.digest},
            {"amount_review": [ANNUAL, 2], "period_review": [ANNUAL, 1], "decision": "revise",
             "amount_digest": self.amount2.digest, "period_digest": self.period1.digest},
        ])

    async def test_revisions_match_in_every_arrival_order(self):
        expected = {(ANNUAL, 1): "revise", (ANNUAL, 2): "publish"}
        for order in itertools.permutations(self.crossed):
            for restart_at in (None, 2):
                with self.subTest(order=[(type(e).__name__, e.revision) for e in order], restart_at=restart_at):
                    self.assert_decisions(await replay(order, restart_at=restart_at), expected)

    async def test_restore_before_and_after_each_reply(self):
        for boundary in range(len(self.crossed) + 1):
            with self.subTest(boundary=boundary):
                self.assert_decisions(await replay(self.crossed, restart_at=boundary), {
                    (ANNUAL, 1): "revise", (ANNUAL, 2): "publish",
                })

    async def test_equal_revision_numbers_on_different_tasks_stay_separate(self):
        other_amount, other_period = review_draft("second-task", 1, "correct-year.json")
        self.assertEqual(await replay([self.amount1, other_period], restart_at=1), [])
        self.assert_decisions(await replay([self.amount1, other_period, other_amount, self.period1]), {
            (ANNUAL, 1): "revise", ("second-task", 1): "publish",
        })

    async def test_same_task_and_revision_cannot_join_different_drafts(self):
        _, annual_period = review_draft(ANNUAL, 1, "correct-year.json")
        for boundary in (None, 1):
            with self.subTest(restart_at=boundary):
                self.assertEqual(await replay([self.amount1, annual_period], restart_at=boundary), [])


if __name__ == "__main__":
    unittest.main()
