import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from a2a.types import a2a_pb2 as pb

from report_review import SOURCE_RECEIPTS, Receipt
from submission_record import load_submission, prepare_submission


class SubmissionRecordTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "报销 #23%2F.sqlite"

    def test_round_trip_keeps_request_bytes_and_exact_receipt_amounts(self):
        receipts = (*SOURCE_RECEIPTS, Receipt("车票", 2**63 + 1), Receipt("free", 0))
        first = prepare_submission(self.path, receipts)
        before = self.path.read_bytes()
        saved = load_submission(self.path)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(saved, first)
        self.assertEqual(saved.receipts, receipts)
        message = pb.SendMessageRequest.FromString(saved.payload).message
        self.assertEqual(message.role, pb.Role.ROLE_USER)
        self.assertEqual(message.metadata["claim_id"], saved.claim_id)
        self.assertEqual([p.text for p in message.parts], ["Send the expense report."])

        other = prepare_submission(self.path.with_name("another.sqlite"), receipts)
        other_message = pb.SendMessageRequest.FromString(other.payload).message
        ids = {saved.claim_id, message.message_id, other.claim_id, other_message.message_id}
        self.assertEqual(len(ids), 4)
        self.assertTrue(all(value.strip() for value in ids))

    def test_two_initial_submissions_cannot_replace_each_other(self):
        start = Barrier(2)

        def submit(receipts):
            start.wait(timeout=5)
            try:
                return prepare_submission(self.path, receipts)
            except FileExistsError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, (SOURCE_RECEIPTS, (Receipt("taxi", 5500),))))
        (winner,) = [result for result in results if result is not None]
        with self.assertRaises(FileExistsError):
            prepare_submission(self.path, winner.receipts)
        self.assertEqual(load_submission(self.path), winner)

    def test_bad_receipts_do_not_reserve_the_path(self):
        for manifest in ((), (Receipt("a", 1), Receipt("a", 1)), (Receipt("b", True),)):
            with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                prepare_submission(self.path, manifest)
            self.assertFalse(self.path.exists())

    def test_missing_or_unreadable_record_is_never_rebuilt(self):
        with self.assertRaises(sqlite3.Error):
            load_submission(self.path)
        self.assertFalse(self.path.exists())
        for data in (b"", b"unreadable"):
            self.path.write_bytes(data)
            with self.assertRaises(sqlite3.Error):
                load_submission(self.path)
            with self.assertRaises(FileExistsError):
                prepare_submission(self.path, SOURCE_RECEIPTS)
            self.assertEqual(self.path.read_bytes(), data)

    def test_changed_message_or_same_price_substitution_fails_validation(self):
        saved = prepare_submission(self.path, SOURCE_RECEIPTS)
        original = self.path.read_bytes()
        message_id = pb.SendMessageRequest.FromString(saved.payload).message.message_id.encode()
        for key in (message_id, b"meal-19"):
            with self.subTest(key=key):
                offset = original.index(key)
                changed = bytearray(original)
                changed[offset + len(key) - 1] ^= 1
                self.path.write_bytes(changed)
                with self.assertRaises(ValueError):
                    load_submission(self.path)
                self.assertEqual(self.path.read_bytes(), changed)
