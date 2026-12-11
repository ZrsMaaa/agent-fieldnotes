"""Drive the interval between committing a lease and delivering its receipt."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from review_store import ReviewStore
from revision_worker import run_next_revision, run_revision


SECOND_NS = 1_000_000_000


class ClaimReceiptTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.first = ReviewStore(directory / "reviews.sqlite")
        self.second = ReviewStore(self.first.path)
        self.first.start("report", {"period": "FY"})
        draft = self.first.submit("report", 0, {"period": "Q4"})
        self.first.decide(draft, "revise", feedback="Use FY")
        self.clock = self.enterContext(patch("time.time_ns", return_value=0))

    def deliver_at(self, method_name, instant, before_delivery=None):
        operation = getattr(self.first, method_name)

        def delayed(*args, **kwargs):
            receipt = operation(*args, **kwargs)
            self.assertTrue(receipt)
            self.clock.return_value = instant
            if before_delivery is not None:
                before_delivery()
            return receipt

        return patch.object(self.first, method_name, delayed)

    def test_known_task_skips_generation_at_exact_expiry(self):
        model = AsyncMock(return_value={"from": "late"})
        with self.deliver_at("claim_revision", SECOND_NS):
            result = asyncio.run(run_revision(self.first, "report", 1, model, ttl_seconds=1))
        model.assert_not_awaited()
        self.assertIsNone(result)
        self.assertEqual(self.second.result("report")["status"], "revise")
        replacement = asyncio.run(run_next_revision(self.second, AsyncMock(return_value={"from": "successor"})))
        self.assertEqual(self.second.decide(replacement, "accept"), "published")

    def test_queue_worker_skips_generation_after_successor_publishes(self):
        def publish_replacement():
            lease = self.second.claim_revision("report", 1)
            self.assertIsNotNone(lease)
            ticket = self.second.submit("report", 1, {"from": "successor"}, claim_token=lease["token"])
            self.assertEqual(self.second.decide(ticket, "accept"), "published")

        model = AsyncMock(return_value={"from": "late"})
        with self.deliver_at("claim_next_revision", SECOND_NS + 1, publish_replacement):
            result = asyncio.run(run_next_revision(self.first, model, ttl_seconds=1))
        model.assert_not_awaited()
        self.assertIsNone(result)
        self.assertEqual(self.first.result("report")["published"], {"from": "successor"})

    def test_live_receipt_can_finish_past_its_original_expiry(self):
        async def model(job):
            self.assertEqual(set(job), {"ticket", "feedback", "token"})
            self.clock.return_value = SECOND_NS
            self.assertIsNone(self.second.claim_revision("report", 1))
            return {"from": "original"}

        with self.deliver_at("claim_revision", SECOND_NS - 1):
            ticket = asyncio.run(run_revision(self.first, "report", 1, model, ttl_seconds=1))
        self.assertEqual(self.second.decide(ticket, "accept"), "published")
        self.assertEqual(self.second.result("report")["published"], {"from": "original"})

    def test_protective_renewal_receipt_can_itself_expire_before_generation(self):
        model = AsyncMock(return_value={"from": "late"})
        with self.deliver_at("claim_next_revision", SECOND_NS - 1):
            with self.deliver_at("renew_revision", 2 * SECOND_NS):
                result = asyncio.run(run_next_revision(self.first, model, ttl_seconds=1))
        model.assert_not_awaited()
        self.assertIsNone(result)
        replacement = asyncio.run(run_next_revision(self.second, AsyncMock(return_value={"from": "successor"})))
        self.assertEqual(self.second.decide(replacement, "accept"), "published")
        self.assertEqual(self.second.result("report")["published"], {"from": "successor"})

    def test_receipt_at_total_deadline_times_out_before_generation(self):
        model = AsyncMock(return_value={"from": "late"})
        with self.deliver_at("claim_next_revision", 10 * SECOND_NS):
            with self.assertRaises(TimeoutError):
                asyncio.run(run_next_revision(self.first, model, ttl_seconds=20, timeout_seconds=10))
        model.assert_not_awaited()
        self.assertIsNotNone(self.second.claim_revision("report", 1))

    def test_lease_capped_by_budget_can_still_generate(self):
        model = AsyncMock(return_value={"period": "FY"})
        with self.deliver_at("claim_revision", 30 * SECOND_NS - 1):
            ticket = asyncio.run(run_revision(self.first, "report", 1, model, ttl_seconds=120, timeout_seconds=30))
        model.assert_awaited_once()
        self.assertEqual(self.second.decide(ticket, "accept"), "published")
