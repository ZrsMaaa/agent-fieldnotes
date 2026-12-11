"""Exercise long model calls, process death and a live upstream call after local timeout."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from multiprocessing import get_context
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from model_handoff import revise_returned
from review_store import ReviewStore


SECOND_NS = 1_000_000_000


async def renewed_expiry(path):
    """Wait until the database has committed an expiry beyond the first lease."""
    async with asyncio.timeout(10):
        with closing(sqlite3.connect(path)) as db:
            while True:
                row = db.execute("SELECT expires_at_ns FROM revision_claims WHERE task_id = ? AND revision = 1",
                                 ("apple",)).fetchone()
                if row is not None and row[0] > SECOND_NS:
                    return row[0]
                await asyncio.sleep(0.025)


def exit_during_research(path, crash):
    with patch("revision_worker.time.time_ns", return_value=0) as clock:
        async def slow(role, payload):
            clock.return_value = SECOND_NS // 2
            if await asyncio.to_thread(crash.wait, 20):
                os._exit(23)
            raise TimeoutError("Parent did not request a crash")

        asyncio.run(revise_returned(ReviewStore(path), "apple", 1, {}, slow, ttl_seconds=1, timeout_seconds=30))


class SlowRevisionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "claims.sqlite"
        self.store = ReviewStore(self.path)
        self.store.start("apple", {"period": "FY"})
        first = self.store.submit("apple", 0, {"period": "Q4"})
        self.store.decide(first, "revise", feedback="Use FY")

    def test_slow_reply_can_commit_after_the_first_lease_interval(self):
        calls = []

        async def race(clock):
            asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
            release = Event()

            def blocked_transport():
                clock.return_value = SECOND_NS // 2
                if not release.wait(20):
                    raise TimeoutError("Competitor did not finish")

            async def slow(role, payload):
                calls.append(role)
                await asyncio.to_thread(blocked_transport)
                return {"period": "FY"}

            async def unexpected(role, payload):
                self.fail("Another worker started generating the same revision")

            other = ReviewStore(self.path)
            first = asyncio.create_task(revise_returned(self.store, "apple", 1, {}, slow,
                                                        ttl_seconds=1, timeout_seconds=30))
            try:
                await renewed_expiry(self.path)
                clock.return_value = SECOND_NS
                self.assertIsNone(await revise_returned(other, "apple", 1, {}, unexpected))
            finally:
                release.set()
                ticket = await first
            self.assertEqual(other.decide(ticket, "accept"), "published")

        with patch("revision_worker.time.time_ns", return_value=0) as clock:
            asyncio.run(race(clock))
        self.assertEqual(calls, ["researcher"])
        self.assertEqual(self.store.result("apple")["published"], {"period": "FY"})

    def test_crash_after_a_renewal_allows_takeover(self):
        ctx = get_context("spawn")
        crash = ctx.Event()
        child = ctx.Process(target=exit_during_research, args=(self.path, crash))
        child.start()
        try:
            expires = asyncio.run(renewed_expiry(self.path))
            crash.set()
            child.join(10)
            self.assertEqual(child.exitcode, 23)
            with patch("review_store.time.time_ns", return_value=expires - 1) as clock:
                self.assertIsNone(self.store.claim_revision("apple", 1))
                clock.return_value = expires
                claim = self.store.claim_revision("apple", 1)
                self.assertIsNotNone(claim)
                second = self.store.submit("apple", 1, {"period": "FY"}, claim_token=claim["token"])
                self.assertEqual(second["revision"], 2)
        finally:
            crash.set()
            if child.is_alive():
                child.terminate()
                child.join(5)

    def test_timed_out_remote_call_cannot_overwrite_its_replacement(self):
        started, finished, release = Event(), Event(), Event()

        def delayed_transport():
            started.set()
            release.wait(20)
            finished.set()
            return {"from": "late transport"}

        async def run(wall_clock):
            async def blocked(role, payload):
                return await asyncio.to_thread(delayed_transport)

            async def replacement(role, payload):
                return {"from": "replacement"}

            try:
                with self.assertRaises(TimeoutError):
                    await revise_returned(self.store, "apple", 1, {}, blocked,
                                          ttl_seconds=10, timeout_seconds=1)
                self.assertTrue(started.is_set())
                self.assertFalse(finished.is_set())
                # Drive the persisted clock to the exact cap. Disk I/O for the
                # successor can take as long as needed after acquisition.
                self.assertIsNone(self.store.claim_revision("apple", 1))
                wall_clock.return_value += 1_000_000_000
                other = ReviewStore(self.path)
                next_ticket = await revise_returned(other, "apple", 1, {}, replacement)
                self.assertIsNotNone(next_ticket)
                self.assertEqual(other.decide(next_ticket, "accept"), "published")
            finally:
                release.set()
        with patch("revision_worker.time.time_ns", return_value=1_000_000_000) as wall_clock:
            asyncio.run(run(wall_clock))
        self.assertTrue(finished.is_set())
        self.assertEqual(self.store.result("apple")["published"], {"from": "replacement"})

    def test_persisted_deadline_can_arrive_before_the_loop_timeout(self):
        with patch("revision_worker.time.time_ns", return_value=0) as wall_clock:
            async def pending(role, payload):
                wall_clock.return_value = 30 * SECOND_NS
                await asyncio.Event().wait()

            with self.assertRaisesRegex(TimeoutError, "renewal exceeded its time budget"):
                asyncio.run(revise_returned(self.store, "apple", 1, {}, pending,
                                            ttl_seconds=0.1, timeout_seconds=30))
            self.assertIsNotNone(self.store.claim_revision("apple", 1))
