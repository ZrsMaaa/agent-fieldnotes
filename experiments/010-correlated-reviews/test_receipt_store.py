from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from receipt_store import ReviewReceipts


def row(task_id, revision, amount, period, status):
    return {"task_id": task_id, "revision": revision, "amount": amount, "period": period, "status": status}


class ReceiptStoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "reviews.sqlite"

    def test_repeated_deliveries_leave_one_verdict_after_reopening(self):
        first = ReviewReceipts(self.path)
        self.assertEqual(first.status(), [])
        self.assertIsNone(first.record("draft", 3, "period", True))
        second = ReviewReceipts(self.path)
        second.record("draft", 3, "period", True)
        self.assertEqual(first.status(), [row("draft", 3, [], [True], "pending")])

        second.record("draft", 3, "amount", True)
        first.record("draft", 3, "amount", True)
        self.assertEqual(ReviewReceipts(self.path).status(), [row("draft", 3, [True], [True], "publish")])

    def test_status_opens_existing_database_without_creating_a_missing_file(self):
        reader = ReviewReceipts(self.path, create=False)
        with self.assertRaises(sqlite3.OperationalError):
            reader.status()
        self.assertFalse(self.path.exists())

        ReviewReceipts(self.path).record("draft", 5, "amount", True)
        self.assertEqual(reader.status(), [row("draft", 5, [True], [], "pending")])

    def test_legacy_database_stays_readable_without_sharing_votes_with_bound_drafts(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE review_receipts (
                    task_id BLOB NOT NULL, revision TEXT NOT NULL,
                    role TEXT NOT NULL, passed INTEGER NOT NULL,
                    PRIMARY KEY (task_id, revision, role, passed)
                ) WITHOUT ROWID
            """)
            db.execute("INSERT INTO review_receipts VALUES (?, '0x1', 'amount', 1)", (b"draft",))
        before = self.path.read_bytes()
        reader = ReviewReceipts(self.path, create=False)
        legacy = row("draft", 1, [True], [], "pending")
        self.assertEqual(reader.status(), [legacy])
        self.assertEqual(self.path.read_bytes(), before)

        store = ReviewReceipts(self.path)
        digest = "a" * 64
        store.record("draft", 1, "period", True, digest=digest)
        self.assertEqual(reader.status(), [
            legacy, {**row("draft", 1, [], [True], "pending"), "digest": digest},
        ])
        store.record("draft", 1, "period", False)
        store.record("draft", 1, "amount", True, digest=digest)
        self.assertEqual(reader.status(), [
            row("draft", 1, [True], [False], "revise"),
            {**row("draft", 1, [True], [True], "publish"), "digest": digest},
        ])

    def test_digest_must_be_a_lowercase_sha256_hex_string(self):
        store = ReviewReceipts(self.path)
        for digest in ("", "A" * 64, "0" * 63, "0" * 65, "f" * 64 + "\n", "ａ" * 64, b"0" * 64, 0):
            with self.subTest(digest=digest), self.assertRaises(ValueError):
                store.record("draft", 1, "amount", True, digest=digest)
        self.assertEqual(store.status(), [])

    def test_concurrent_redelivery_and_conflict_stay_with_their_digests(self):
        first, second = "1" * 64, "2" * 64
        votes = [
            (second, "period", True), (first, "amount", True), (first, "amount", False),
            (second, "period", True), (second, "amount", False), (first, "period", True),
        ]
        ready = Barrier(len(votes), timeout=10)

        def deliver(vote):
            digest, role, passed = vote
            store = ReviewReceipts(self.path)
            ready.wait()
            store.record("draft", 1, role, passed, digest=digest)

        with ThreadPoolExecutor(max_workers=len(votes)) as pool:
            list(pool.map(deliver, votes))
        self.assertEqual(ReviewReceipts(self.path, create=False).status(), [
            {**row("draft", 1, [False, True], [True], "conflict"), "digest": first},
            {**row("draft", 1, [False], [True], "revise"), "digest": second},
        ])

    def test_rejection_needs_both_reviewers_before_requesting_revision(self):
        store = ReviewReceipts(self.path)
        for revision, amount, period in [(1, True, False), (2, False, True), (3, False, False)]:
            store.record("draft", revision, "amount", amount)
            store.record("draft", revision, "period", period)
        store.record("draft", 4, "amount", False)
        self.assertEqual(store.status(), [
            row("draft", 1, [True], [False], "revise"),
            row("draft", 2, [False], [True], "revise"),
            row("draft", 3, [False], [False], "revise"),
            row("draft", 4, [False], [], "pending"),
        ])

    def test_conflict_precedes_pending_and_survives_new_votes_and_replays(self):
        store = ReviewReceipts(self.path)
        store.record("a", 1, "amount", True)
        store.record("a", 1, "amount", False)
        store.record("b", 1, "period", False)
        store.record("b", 1, "period", True)
        conflicted = store.status()
        self.assertEqual(conflicted, [
            row("a", 1, [False, True], [], "conflict"),
            row("b", 1, [], [False, True], "conflict"),
        ])
        self.assertIs(conflicted[0]["amount"][0], False)
        self.assertIs(conflicted[0]["amount"][1], True)

        reopened = ReviewReceipts(self.path)
        reopened.record("a", 1, "amount", True)
        reopened.record("a", 1, "period", True)
        reopened.record("b", 1, "period", False)
        reopened.record("b", 1, "amount", False)
        self.assertEqual(store.status(), [
            row("a", 1, [False, True], [True], "conflict"),
            row("b", 1, [False], [False, True], "conflict"),
        ])

    def test_status_keeps_each_task_and_sorts_all_integer_revisions_numerically(self):
        store = ReviewReceipts(self.path)
        large_revision = 2 ** 70
        store.record("稿:一", large_revision, "period", True)
        store.record("稿:一", 10, "amount", True)
        store.record("稿:一", -2, "period", False)
        store.record("稿:一", 2, "period", True)
        store.record("", 2, "amount", False)
        store.record("稿:一", 0, "amount", True)
        self.assertEqual(store.status(), [
            row("", 2, [False], [], "pending"),
            row("稿:一", -2, [], [False], "pending"),
            row("稿:一", 0, [True], [], "pending"),
            row("稿:一", 2, [], [True], "pending"),
            row("稿:一", 10, [True], [], "pending"),
            row("稿:一", large_revision, [], [True], "pending"),
        ])

    def test_task_ids_round_trip_without_merging_distinct_python_strings(self):
        store = ReviewReceipts(self.path)
        task_ids = ["a\0b", "a\0c", "\ud800", "\ud800\udc00", "\U00010000"]
        for task_id in reversed(task_ids):
            store.record(task_id, 1, "amount", True)
        self.assertEqual([draft["task_id"] for draft in store.status()], task_ids)

    def test_concurrent_connections_preserve_each_distinct_verdict(self):
        votes = [("amount", True), ("period", True), ("amount", False), ("amount", True)]
        ready = Barrier(len(votes), timeout=10)

        def deliver(vote):
            store = ReviewReceipts(self.path)
            ready.wait()
            store.record("draft", 1, *vote)

        with ThreadPoolExecutor(max_workers=len(votes)) as pool:
            list(pool.map(deliver, votes))
        self.assertEqual(ReviewReceipts(self.path).status(), [
            row("draft", 1, [False, True], [True], "conflict"),
        ])

    def test_invalid_role_and_non_boolean_verdicts_are_rejected(self):
        store = ReviewReceipts(self.path)
        for role, passed in [("ammount", True), ("period", "false"), ("amount", 1), ("period", None)]:
            with self.subTest(role=role, passed=passed), self.assertRaises(ValueError):
                store.record("draft", 1, role, passed)
        self.assertEqual(store.status(), [])


if __name__ == "__main__":
    unittest.main()
