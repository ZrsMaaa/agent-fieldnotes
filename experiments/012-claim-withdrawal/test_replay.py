import asyncio
import unittest

from replay import replay


class ReplayTests(unittest.TestCase):
    def test_six_submission_schedules(self):
        # Workflow, receipt at handler return, worker, withdrawal reply, final state.
        expected = {
            "ordinary": ("posted", "posted", "posted", None, "posted"),
            "cancel_only": ("cancelled", "pending", "posted", None, "posted"),
            "withdraw_first": (
                "cancelled",
                "pending",
                "withdrawn",
                "withdrawn",
                "withdrawn",
            ),
            "posting_commits": ("cancelled", "pending", "posted", "posted", "posted"),
            "posting_rolls_back": (
                "cancelled",
                "pending",
                "rolled_back",
                "withdrawn",
                "withdrawn",
            ),
            "already_posted": ("cancelled", "posted", "posted", "posted", "posted"),
        }
        rows = asyncio.run(replay())
        self.assertCountEqual([r["case"] for r in rows], expected)
        self.assertEqual(len({r["claim"] for r in rows}), len(rows))
        for row in rows:
            with self.subTest(case=row["case"]):
                self.assertEqual(
                    tuple(
                        row[k]
                        for k in (
                            "workflow",
                            "at_return",
                            "worker",
                            "withdrawal",
                            "decision",
                        )
                    ),
                    expected[row["case"]],
                )
                self.assertEqual(row["stored"], row["workflow"])
                self.assertEqual(
                    row["cents"], 5500 if row["decision"] == "posted" else 0
                )
                self.assertEqual(row["changed"], "conflict")
                self.assertEqual(row["retry"], row["decision"])
