import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from review_join import FIXTURES, PeriodReview, fixture, replay, review_claim
from test_receipt_workflow import run_cli
from ticket_trials import TASK, ReviewStore, apply_receipts, issue_tickets, review_ticket, run_trial


class TicketTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = self.directory / "reviews.sqlite"
        self.evidence = fixture("apple.json")

    async def test_crossed_passes_cannot_publish_either_wrong_answer(self):
        result = await run_trial(self.directory)
        self.assertEqual([row["status"] for row in result["unbound"]], ["publish"])
        crossed = result["after_crossed_passes"]
        self.assertEqual([row["status"] for row in crossed], ["pending", "pending"])
        self.assertCountEqual(
            [(row["amount"], row["period"]) for row in crossed], [([True], []), ([], [True])]
        )
        self.assertEqual(len({row["digest"] for row in crossed}), 2)
        self.assertEqual(result["both_revised"], 48)
        self.assertEqual(result["producer_effects"], {
            "wrong_period": "revise", "wrong_amount": "revise", "correct": "published",
        })
        for name in ("wrong_period", "wrong_amount", "correct"):
            producer = ReviewStore(self.directory / f"{name}.sqlite")
            expected = fixture("correct-year.json") if name == "correct" else None
            self.assertEqual(producer.result(TASK)["published"], expected)

    async def test_the_same_answer_checked_against_a_different_source_or_question(self):
        store, ticket = issue_tickets(self.directory)["correct"]
        amount, period = review_ticket(ticket, self.evidence)
        corrected_source = fixture("apple.json")
        annual = next(c for c in corrected_source["cells"] if c["id"] == "net-sales-3")
        annual["amount"] = "391036"
        other_question = {**ticket["target"], "fiscal_year": 2023}
        _, other_period = review_ticket(ticket, corrected_source)
        other_amount, _ = review_claim(TASK, 1, ticket["candidate"], other_question, self.evidence)
        legacy = PeriodReview(task_id=TASK, revision=1, passed=True)
        replies = [amount, other_period, other_amount, legacy]
        self.assertEqual(await replay(replies, restart_at=1), [])
        rows = await replay(replies, restart_at=2, receipt_db=self.database)
        self.assertEqual([row["status"] for row in rows], ["pending"] * 4)
        self.assertEqual(apply_receipts(store, ticket, self.evidence, self.database), "pending")

        reordered = dict(reversed(list(ticket["candidate"].items())))
        _, same_period = review_claim(TASK, 1, reordered, ticket["target"], self.evidence)
        self.assertEqual(same_period.digest, period.digest)
        await replay([same_period, period], receipt_db=self.database)
        self.assertEqual(apply_receipts(store, ticket, corrected_source, self.database), "pending")
        self.assertEqual(apply_receipts(store, ticket, self.evidence, self.database), "published")
        self.assertEqual(apply_receipts(store, ticket, self.evidence, self.database), "duplicate")

    async def test_reread_committed_votes_before_applying_an_earlier_approval(self):
        store, ticket = issue_tickets(self.directory)["correct"]
        amount, period = review_ticket(ticket, self.evidence)
        (approved,) = await replay([period, amount], receipt_db=self.database)
        self.assertEqual(approved["status"], "publish")
        await replay(
            [amount.model_copy(update={"passed": False})], receipt_db=self.database,
        )
        self.assertEqual(apply_receipts(store, ticket, self.evidence, self.database), "conflict")
        self.assertEqual(store.pending(TASK), ticket)

    async def test_same_text_in_a_new_revision_still_requires_fresh_approval(self):
        store, ticket = issue_tickets(self.directory)["correct"]
        await replay(review_ticket(ticket, self.evidence), receipt_db=self.database)
        replacement = store.submit(TASK, 1, ticket["candidate"])
        self.assertEqual(apply_receipts(store, ticket, self.evidence, self.database), "stale")
        self.assertEqual(apply_receipts(store, replacement, self.evidence, self.database), "pending")
        self.assertEqual(store.pending(TASK), replacement)
        self.assertIsNone(store.result(TASK)["published"])

    def test_a_null_question_cannot_turn_off_target_verification(self):
        target = self.directory / "empty.json"
        target.write_text("null", encoding="utf-8")
        for role in ("amount", "period"):
            result = run_cli(
                "review", self.database, TASK, "1", role, str(FIXTURES / "quarter-answer.json"),
                str(target), str(FIXTURES / "apple.json"),
            )
            self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(self.database.exists())

    def test_cli_computes_each_vote_from_files_in_separate_processes(self):
        def review(role, path):
            result = run_cli(
                "review", self.database, TASK, "1", role, str(path),
                str(FIXTURES / "annual-question.json"), str(FIXTURES / "apple.json"),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        quarterly = FIXTURES / "wrong-period.json"
        annual = FIXTURES / "correct-year.json"
        (first,) = review("amount", quarterly)
        self.assertEqual(first["status"], "pending")
        mixed = review("period", annual)
        self.assertEqual([row["status"] for row in mixed], ["pending", "pending"])
        annual_digest, = {row["digest"] for row in mixed} - {first["digest"]}
        review("amount", annual)
        final = review("period", quarterly)
        self.assertEqual({row["digest"]: row["status"] for row in final}, {
            first["digest"]: "revise", annual_digest: "publish",
        })
        failed = run_cli("review", self.database, TASK, "1", "amount", "missing", str(annual), str(annual))
        self.assertEqual(failed.returncode, 2)
        self.assertEqual(json.loads(run_cli("status", self.database).stdout), final)
