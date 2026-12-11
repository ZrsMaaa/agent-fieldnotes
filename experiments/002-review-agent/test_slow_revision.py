"""Exercise long model calls, process death and a live upstream call after local timeout."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import get_context
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from model_handoff import revise_returned
from review_store import ReviewStore


def exit_during_research(path, ready, crash):
    async def slow(role, payload):
        ready.set()
        await asyncio.to_thread(crash.wait, 20)
        os._exit(23)

    asyncio.run(revise_returned(ReviewStore(path), "apple", 1, {}, slow, ttl_seconds=1, timeout_seconds=15))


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

        async def race():
            asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
            started, release = asyncio.Event(), Event()

            async def slow(role, payload):
                calls.append(role)
                started.set()
                await asyncio.to_thread(release.wait, 10)
                return {"period": "FY"}

            async def unexpected(role, payload):
                self.fail("Another worker started generating the same revision")

            other = ReviewStore(self.path)
            first = asyncio.create_task(revise_returned(self.store, "apple", 1, {}, slow,
                                                        ttl_seconds=1, timeout_seconds=12))
            try:
                await asyncio.wait_for(started.wait(), 5)
                await asyncio.sleep(1.4)
                self.assertIsNone(await asyncio.wait_for(
                    revise_returned(other, "apple", 1, {}, unexpected), timeout=2))
            finally:
                release.set()
                ticket = await first
            self.assertEqual(other.decide(ticket, "accept"), "published")

        asyncio.run(race())
        self.assertEqual(calls, ["researcher"])
        self.assertEqual(self.store.result("apple")["published"], {"period": "FY"})

    def test_crash_after_a_renewal_allows_takeover(self):
        ctx = get_context("spawn")
        ready, crash = ctx.Event(), ctx.Event()
        child = ctx.Process(target=exit_during_research, args=(self.path, ready, crash))
        child.start()
        try:
            self.assertTrue(ready.wait(10))
            time.sleep(1.4)
            self.assertIsNone(self.store.claim_revision("apple", 1))
            crash.set()
            child.join(10)
            self.assertEqual(child.exitcode, 23)
            deadline = time.monotonic() + 4
            while (claim := self.store.claim_revision("apple", 1)) is None:
                if time.monotonic() >= deadline:
                    self.fail("The departed worker kept its lease beyond the renewal interval")
                time.sleep(0.025)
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
                wall_clock.return_value = 1_000_000_000
                await asyncio.Event().wait()

            with self.assertRaises(TimeoutError):
                asyncio.run(revise_returned(self.store, "apple", 1, {}, pending,
                                            ttl_seconds=0.1, timeout_seconds=1))
            self.assertIsNotNone(self.store.claim_revision("apple", 1))
