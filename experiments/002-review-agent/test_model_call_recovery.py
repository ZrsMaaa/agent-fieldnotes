"""Recover a researcher across a crash on either side of saving the model answer."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from multiprocessing import get_context
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from model_handoff import UncertainModelCall, revise_returned
from review_store import ReviewStore


SECOND_NS = 1_000_000_000
TABLE = {"FY": 391035, "Q4": 94930}
MODEL = "local-financial-reader-v1"


def recorded_model(service_path, *, crash_before_return=False):
    async def call(role, payload):
        with closing(sqlite3.connect(service_path)) as db, db:
            execution = db.execute("INSERT INTO calls(role, payload) VALUES(?, ?)",
                                   (role, json.dumps(payload, sort_keys=True))).lastrowid
        if crash_before_return:
            os._exit(71)
        return {"amount": payload["table"]["FY"], "execution": execution}

    return call


def crash_worker(review_path, service_path, boundary):
    store = ReviewStore(review_path)
    if boundary == "before_submit":
        def stop(*args, **kwargs):
            os._exit(72)
        store.submit = stop
    call = recorded_model(service_path, crash_before_return=boundary == "before_return")
    with patch("time.time_ns", return_value=0):
        asyncio.run(revise_returned(store, "apple", 1, TABLE, call, model=MODEL, ttl_seconds=1))


class ModelCallRecoveryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.service_path = root / "service.sqlite"
        self.store = ReviewStore(root / "review.sqlite")
        self.store.start("apple", {"period": "FY"})
        draft = self.store.submit("apple", 0, {"amount": TABLE["Q4"]})
        self.assertEqual(self.store.decide(draft, "revise", feedback="Use annual sales"), "revise")
        with closing(sqlite3.connect(self.service_path)) as db, db:
            db.execute("CREATE TABLE calls(id INTEGER PRIMARY KEY, role TEXT, payload TEXT)")

    def service_requests(self):
        with closing(sqlite3.connect(self.service_path)) as db:
            return db.execute("SELECT role, payload FROM calls ORDER BY id").fetchall()

    def crash_at(self, boundary, exitcode):
        process = get_context("spawn").Process(target=crash_worker,
                                               args=(self.store.path, self.service_path, boundary))
        process.start()
        try:
            process.join(20)
            self.assertEqual(process.exitcode, exitcode)
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            process.close()
        self.assertEqual(self.store.result("apple"), {"task_id": "apple", "revision": 1,
                                                      "status": "revise", "published": None})
        self.assertEqual(len(self.service_requests()), 1)

    def takeover(self, at_second, *, table=TABLE, model=MODEL, **kwargs):
        with patch("time.time_ns", return_value=at_second * SECOND_NS):
            return asyncio.run(revise_returned(ReviewStore(self.store.path), "apple", 1, table,
                                               recorded_model(self.service_path), model=model,
                                               ttl_seconds=1, **kwargs))

    def check_publication(self, ticket, execution):
        self.assertEqual(self.store.pending("apple"), ticket)
        self.assertEqual(ticket["revision"], 2)
        self.assertEqual(ticket["candidate"], {"amount": TABLE["FY"], "execution": execution})
        self.assertEqual(self.store.decide(ticket, "accept"), "published")
        self.assertEqual(self.store.result("apple")["published"], ticket["candidate"])

    def test_uncertain_delivery_requires_an_explicit_retry_of_that_attempt(self):
        self.crash_at("before_return", 71)
        with self.assertRaises(UncertainModelCall) as caught:
            self.takeover(1)
        self.assertEqual(len(self.service_requests()), 1)
        attempt = caught.exception.attempt
        with self.assertRaises(ValueError):
            self.takeover(1, model="different-model", retry_attempt=attempt)
        with self.assertRaises(ValueError):
            self.takeover(1, table={"FY": 17}, retry_attempt=attempt)
        self.assertEqual(len(self.service_requests()), 1)
        # Failed inspection and input mismatches must not lock out the authorized retry.
        ticket = self.takeover(1, retry_attempt=attempt)
        first, second = self.service_requests()
        self.assertEqual(second, first)
        self.check_publication(ticket, execution=2)

    def test_saved_model_answer_survives_process_exit_before_submit(self):
        self.crash_at("before_submit", 72)
        ticket = self.takeover(1)
        self.assertEqual(len(self.service_requests()), 1)
        self.check_publication(ticket, execution=1)

    def test_answer_is_recoverable_while_the_transport_pool_is_full(self):
        async def run():
            loop = asyncio.get_running_loop()
            loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
            release = Event()
            transport = loop.run_in_executor(None, release.wait, 15)
            try:
                with patch.object(self.store, "submit", side_effect=RuntimeError("interrupted submit")):
                    with self.assertRaisesRegex(RuntimeError, "interrupted submit"):
                        await revise_returned(self.store, "apple", 1, TABLE, recorded_model(self.service_path),
                                              model=MODEL, ttl_seconds=1, timeout_seconds=5)
            finally:
                release.set()
                await transport

        with patch("time.time_ns", return_value=0):
            asyncio.run(run())
        ticket = self.takeover(1)
        self.assertEqual(len(self.service_requests()), 1)
        self.check_publication(ticket, execution=1)

    def test_delayed_durable_claim_skips_provider_after_lease_expiry(self):
        with patch("time.time_ns", return_value=0) as clock:
            claim = self.store.claim_revision

            def delayed(*args, **kwargs):
                receipt = claim(*args, **kwargs)
                clock.return_value = SECOND_NS
                return receipt

            with patch.object(self.store, "claim_revision", delayed):
                ticket = asyncio.run(revise_returned(self.store, "apple", 1, TABLE,
                                                     recorded_model(self.service_path), model=MODEL, ttl_seconds=1))
        self.assertIsNone(ticket)
        self.assertEqual(self.service_requests(), [])
        self.assertEqual(self.store.result("apple")["status"], "revise")

    def test_queued_answer_is_saved_after_worker_timeout_without_submitting(self):
        release = Event()
        with ThreadPoolExecutor(max_workers=1) as store_pool, patch("revision_worker._store_threads", store_pool):
            async def answer(role, payload):
                store_pool.submit(release.wait, 15)
                return await recorded_model(self.service_path)(role, payload)

            try:
                with patch("time.time_ns", return_value=0), self.assertRaises(TimeoutError):
                    asyncio.run(revise_returned(self.store, "apple", 1, TABLE, answer,
                                                model=MODEL, ttl_seconds=5, timeout_seconds=1))
            finally:
                release.set()

        self.assertEqual(len(self.service_requests()), 1)
        self.assertEqual(self.store.result("apple")["status"], "revise")
        ticket = self.takeover(1)
        self.assertEqual(len(self.service_requests()), 1)
        self.check_publication(ticket, execution=1)
