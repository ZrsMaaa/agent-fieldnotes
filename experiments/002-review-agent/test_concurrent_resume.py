"""Interleave independent connections to the same Apple review database, offline."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from model_handoff import TASK, create_trial_database, fixture, resume_trial, trial
from review_store import ReviewStore

APPROVE = {"decision": "accept", "feedback": "OK"}
RETURN = {"decision": "revise", "feedback": "Check the citation"}


class TrialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "review.sqlite"
        self.store = ReviewStore(path)
        self.peer = ReviewStore(path)

    async def test_change_to_callers_table_does_not_approve_a_wrong_amount(self):
        table = fixture("apple.json")

        async def answer(role, request):
            if role == "researcher":
                next(c for c in table["cells"] if c["id"] == "net-sales-3")["amount"] = "400000"
                return {**fixture("correct-year.json"), "amount": "400.000"}
            return APPROVE

        result = await trial(self.store, answer, table=table)
        self.assertEqual(result["final"]["status"], "revise")
        self.assertIn("amount", self.peer.revision_request(TASK)["feedback"])

    async def test_resume_does_not_replace_a_first_draft_returned_during_startup(self):
        self.store.start(TASK, fixture("annual-question.json"))
        first = self.store.submit(TASK, 0, fixture("correct-year.json"))
        submit = self.store.submit

        def return_first(*args, **kwargs):
            self.assertEqual(self.peer.decide(first, "revise", feedback="Check source"), "revise")
            return submit(*args, **kwargs)

        async def unexpected_call(role, request):
            self.fail(f"Unexpected {role} request")

        with patch.object(self.store, "submit", return_first), self.assertRaisesRegex(ValueError, "revision 1"):
            await resume_trial(self.store, unexpected_call, "offline", None)
        self.assertEqual(self.peer.revision_request(TASK), {"ticket": first, "feedback": "Check source"})

    async def test_initial_run_cannot_claim_another_reviewers_approval(self):
        async def answer(role, request):
            if role == "researcher":
                return fixture("correct-year.json")
            ticket = self.peer.pending(TASK)
            if ticket["revision"] == 3:
                self.assertEqual(self.peer.decide(ticket, "accept"), "published")
                return RETURN
            return APPROVE

        with self.assertRaisesRegex(ValueError, "conflict"):
            await trial(self.store, answer)
        self.assertEqual(self.peer.result(TASK)["published"], fixture("correct-year.json"))

    async def test_competing_second_draft_stops_the_initial_review(self):
        stopped = asyncio.Event()

        async def review(role, request):
            self.peer.submit(TASK, 1, fixture("quarter-answer.json"))
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        with self.assertRaisesRegex(ValueError, "revision 1"):
            await asyncio.wait_for(trial(self.store, review), timeout=10)
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.peer.pending(TASK)["revision"], 2)


class ConcurrentResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "review.sqlite"
        create_trial_database(path)
        self.store = ReviewStore(path)
        self.other = ReviewStore(path)
        self.second = self.store.submit(TASK, 1, fixture("quarter-answer.json"))
        self.roles = []

    def return_third(self):
        third = self.other.submit(TASK, 2, fixture("correct-year.json"))
        self.assertEqual(self.other.decide(third, "revise", feedback="New feedback"), "revise")

    async def approve(self, role, request):
        self.roles.append(role)
        return APPROVE if role == "reviewer" else fixture("correct-year.json")

    def assert_third_untouched(self):
        self.assertEqual(self.other.result(TASK)["revision"], 3)
        self.assertEqual(self.other.revision_request(TASK)["feedback"], "New feedback")
        self.assertIsNotNone(self.other.claim_revision(TASK, 3))

    async def test_late_second_review_cannot_pick_up_a_newer_return(self):
        async def late(role, request):
            if not self.roles:
                self.return_third()
            return await self.approve(role, request)

        with self.assertRaisesRegex(ValueError, "stale"):
            await resume_trial(self.store, late, "offline", None)
        self.assertEqual(self.roles, ["reviewer"])
        self.assert_third_untouched()

    async def test_head_moves_after_the_review_commits_but_before_claim(self):
        decide = self.store.decide

        def advance(*args, **kwargs):
            outcome = decide(*args, **kwargs)
            if outcome == "revise":
                self.return_third()
            return outcome

        with patch.object(self.store, "decide", advance), self.assertRaisesRegex(ValueError, "revision 2"):
            await resume_trial(self.store, self.approve, "offline", None)
        self.assertEqual(self.roles, ["reviewer"])
        self.assert_third_untouched()

    async def test_resume_of_a_return_is_bound_to_the_entry_revision(self):
        self.store.decide(self.second, "revise", feedback="Original feedback")
        result = self.store.result

        def advance(task):
            state = result(task)
            if state["revision"] == 2:
                self.return_third()
            return state

        with patch.object(self.store, "result", advance), self.assertRaisesRegex(RuntimeError, "revision 2"):
            await resume_trial(self.store, self.approve, "offline", None)
        self.assertEqual(self.roles, [])
        self.assert_third_untouched()

    async def test_revision_moves_after_reading_the_return_but_before_claiming_it(self):
        result = self.store.result

        def advance(task):
            state = result(task)
            if state["status"] == "revise" and state["revision"] == 2:
                self.return_third()
            return state

        with patch.object(self.store, "result", advance), self.assertRaisesRegex(RuntimeError, "revision 2"):
            await resume_trial(self.store, self.approve, "offline", None)
        self.assertEqual(self.roles, ["reviewer"])
        self.assert_third_untouched()

    async def test_conflicting_feedback_does_not_launch_a_researcher(self):
        async def other_feedback(role, request):
            if not self.roles:
                self.other.decide(self.second, "revise", feedback="Different feedback")
            return await self.approve(role, request)

        with self.assertRaisesRegex(ValueError, "conflict"):
            await resume_trial(self.store, other_feedback, "offline", None)
        self.assertEqual(self.roles, ["reviewer"])
        self.assertEqual(self.other.revision_request(TASK)["feedback"], "Different feedback")

    async def test_late_rejection_does_not_report_another_reviewers_publication(self):
        ticket = self.store.submit(TASK, 2, fixture("correct-year.json"))

        async def reject(role, request):
            self.assertEqual(self.other.decide(ticket, "accept"), "published")
            return RETURN

        with self.assertRaisesRegex(ValueError, "conflict"):
            await resume_trial(self.store, reject, "offline", None)
        self.assertEqual(self.other.result(TASK)["published"], ticket["candidate"])

    async def test_late_approval_does_not_report_another_reviewers_rejection(self):
        ticket = self.store.submit(TASK, 2, fixture("correct-year.json"))

        async def accept(role, request):
            self.assertEqual(self.other.decide(ticket, "revise", feedback="Fix citation"), "revise")
            return APPROVE

        with self.assertRaisesRegex(ValueError, "conflict"):
            await resume_trial(self.store, accept, "offline", None)
        self.assertEqual(self.other.revision_request(TASK)["feedback"], "Fix citation")

    async def test_identical_final_approval_is_idempotent(self):
        ticket = self.store.submit(TASK, 2, fixture("correct-year.json"))

        async def accept(role, request):
            self.assertEqual(self.other.decide(ticket, "accept"), "published")
            return APPROVE

        result = await resume_trial(self.store, accept, "offline", None)
        self.assertEqual(result["published"], ticket["candidate"])

    async def test_final_return_does_not_report_a_later_publication(self):
        self.store.submit(TASK, 2, fixture("correct-year.json"))
        decide = self.store.decide

        def advance(*args, **kwargs):
            outcome = decide(*args, **kwargs)
            fourth = self.other.submit(TASK, 3, fixture("correct-year.json"))
            self.assertEqual(self.other.decide(fourth, "accept"), "published")
            return outcome

        async def reject(role, request):
            return RETURN

        with patch.object(self.store, "decide", advance), self.assertRaisesRegex(ValueError, "revision 3"):
            await resume_trial(self.store, reject, "offline", None)
        self.assertEqual(self.store.result(TASK)["revision"], 4)

    async def test_stale_pending_read_does_not_review_a_newer_ticket(self):
        result = self.store.result

        def advance(task):
            state = result(task)
            if state["revision"] == 2:
                self.other.submit(TASK, 2, fixture("correct-year.json"))
            return state

        with patch.object(self.store, "result", advance), self.assertRaisesRegex(ValueError, "revision 2"):
            await resume_trial(self.store, self.approve, "offline", None)
        self.assertEqual(self.roles, [])
        self.assertEqual(self.other.pending(TASK)["revision"], 3)

    async def check_original_amount(self, changed_role):
        wrong = {**fixture("correct-year.json"), "amount": "400.000"}
        self.store.decide(self.second, "revise", feedback="Check annual sales")

        async def normalize(role, request):
            if role == changed_role:
                cell = next(c for c in request["table"]["cells"] if c["id"] == "net-sales-3")
                cell["amount"] = "400000"
            return wrong if role == "researcher" else APPROVE

        result = await resume_trial(self.store, normalize, None, None)
        self.assertEqual(result["status"], "revise")
        self.assertIsNone(result["published"])
        self.assertIn("amount", self.store.revision_request(TASK)["feedback"])

    async def test_researcher_cannot_change_the_reference_amount(self):
        await self.check_original_amount("researcher")

    async def test_reviewer_cannot_change_the_reference_amount(self):
        await self.check_original_amount("reviewer")

    async def test_invalid_receipt_never_reports_success(self):
        ticket = self.store.submit(TASK, 2, fixture("correct-year.json"))

        async def change_candidate(role, request):
            request["candidate"]["amount"] = "0"
            return APPROVE

        with self.assertRaisesRegex(ValueError, "invalid"):
            await resume_trial(self.store, change_candidate, "offline", None)
        self.assertEqual(self.other.pending(TASK), ticket)
