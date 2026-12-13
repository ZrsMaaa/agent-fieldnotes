import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, closing
from itertools import product
import time

import psycopg

from ledger import create_tables, decide, receipt, register
from local_postgres import database


class LedgerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        cls.connect = staticmethod(stack.enter_context(database()))
        cls.reader = stack.enter_context(cls.connect(autocommit=True))
        create_tables(cls.reader)

    def test_negative_control_separate_flags(self):
        self.reader.execute("CREATE TABLE withdrawals(id text PRIMARY KEY)")
        self.reader.execute("CREATE TABLE postings(id text PRIMARY KEY)")
        insert = (
            "INSERT INTO postings SELECT %s WHERE NOT EXISTS (SELECT FROM withdrawals WHERE id=%s)",
            "INSERT INTO withdrawals SELECT %s WHERE NOT EXISTS (SELECT FROM postings WHERE id=%s)",
        )
        for first, overlap in product((0, 1), (False, True)):
            key = f"flags-{first}-{overlap}"
            with self.subTest(first=first, overlap=overlap):
                with self.connect() as a, self.connect() as b:
                    a.execute(insert[first], (key, key))
                    if not overlap:
                        a.commit()
                    b.execute(insert[1 - first], (key, key))
                    b.commit()
                self.assertEqual(
                    self.reader.execute(
                        """SELECT EXISTS(SELECT FROM postings WHERE id=%s),
                              EXISTS(SELECT FROM withdrawals WHERE id=%s)""",
                        (key, key),
                    ).fetchone(),
                    (overlap or first == 0, overlap or first == 1),
                )

    def test_first_commit_wins_even_if_the_first_writer_disappears(self):
        actions = ("posted", "withdrawn")
        for first, second, end in product(
            actions, actions, ("commit", "rollback", "disconnect")
        ):
            key = f"{first}-{second}-{end}"
            items = {key + "-1": 2000, key + "-2": 2000}
            with self.subTest(first=first, second=second, end=end):
                register(self.reader, key, items)
                expected = first if end == "commit" else second
                pid = Future()

                def compete():
                    with self.connect() as b:
                        pid.set_result(b.info.backend_pid)
                        return decide(b, key, items, second)

                with ThreadPoolExecutor(1) as pool, closing(self.connect()) as a:
                    # Start an outer transaction so decide() releases only its savepoint.
                    a.execute("SELECT 1")
                    self.assertEqual(decide(a, key, items, first), first)
                    other = pool.submit(compete)
                    target = pid.result(timeout=5)
                    deadline = time.monotonic() + 5
                    query = "SELECT %s = ANY(pg_blocking_pids(%s))"
                    pair = (a.info.backend_pid, target)
                    while not self.reader.execute(query, pair).fetchone()[0]:
                        if other.done() or time.monotonic() > deadline:
                            self.fail(
                                "The second transaction did not wait on the first"
                            )
                        time.sleep(0.01)
                    self.assertEqual(receipt(self.reader, key), ("pending", {}))
                    if end == "commit":
                        a.commit()
                    elif end == "rollback":
                        a.rollback()
                    else:
                        a.close()
                    self.assertEqual(other.result(timeout=10), expected)
                self.assertEqual(
                    receipt(self.reader, key),
                    (expected, items if expected == "posted" else {}),
                )

    def test_receipt_reuse_does_not_leave_a_partial_decision(self):
        db = self.reader
        register(db, "earlier", {"shared": 500})
        decide(db, "earlier", {"shared": 500}, "posted")
        items = {"fresh": 1500, "shared": 500}
        register(db, "later", items)
        with self.assertRaises(psycopg.errors.UniqueViolation):
            decide(db, "later", items, "posted")
        self.assertEqual(receipt(db, "later"), ("pending", {}))
        self.assertEqual(receipt(db, "earlier"), ("posted", {"shared": 500}))
        self.assertEqual(decide(db, "later", items, "withdrawn"), "withdrawn")

    def test_retries_bind_the_claim_to_the_original_ticket_amounts(self):
        db = self.reader
        items = {"train": 1000, "meal": 2000}
        register(db, "original", items)
        changed = {"train": 2000, "meal": 1000}
        for action in ("posted", "withdrawn"):
            self.assertEqual(decide(db, "unknown", items, action), "missing")
            self.assertEqual(decide(db, "original", changed, action), "conflict")
        self.assertEqual(receipt(db, "original"), ("pending", {}))
        self.assertEqual(decide(db, "original", items, "posted"), "posted")
        self.assertEqual(decide(db, "original", changed, "posted"), "conflict")
        self.assertEqual(
            decide(db, "original", dict(reversed(items.items())), "withdrawn"), "posted"
        )
        self.assertEqual(receipt(db, "original"), ("posted", items))

    def test_reject_invalid_inputs_before_a_write(self):
        db = self.reader
        for items in ({}, {"": 3}, {"a": True}, {"a": 1.5}, {"a": -1}, {"a": 2**31}):
            with self.subTest(items=items), self.assertRaises(ValueError):
                register(db, "bad", items)
        self.assertIsNone(receipt(db, "bad"))
        with self.assertRaises(ValueError):
            decide(db, "missing", {"a": 1}, "pending")
