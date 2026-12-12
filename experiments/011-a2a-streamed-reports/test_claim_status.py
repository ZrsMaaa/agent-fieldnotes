import json
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from claim_ledger import book_claim, ledger_totals
from claim_status import lookup_claim
from report_review import Receipt
from test_claim_ledger import expense_task


class ClaimStatusTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.ledger = directory / "报销 #23%2F.sqlite"

    def book(self, claim_id, receipts):
        task = expense_task("task", receipts)
        book_claim(
            self.ledger, claim_id, task, expected_task_id=task.id,
            limit_cents=sum(receipt.cents for receipt in receipts),
            source_receipts=receipts,
        )

    def command(self, claim_id):
        script = Path(__file__).with_name("claim_status.py").resolve()
        return subprocess.run(
            [sys.executable, "-I", "-S", str(script), self.ledger.name, claim_id],
            cwd=self.ledger.parent, capture_output=True, text=True, timeout=10, check=False,
        )

    def assert_command_fails(self, claim_id):
        result = self.command(claim_id)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.strip())

    def test_cli_returns_only_the_exact_claim_with_sorted_receipts_and_integer_cents(self):
        claim_id = " 票'%_ "
        large = 2**63 + 1
        self.book(claim_id, (
            Receipt("z-meal", 2000), Receipt("a-rail", large), Receipt("b-meal", 2000),
        ))
        self.book(claim_id.strip(), (Receipt("other", 99),))
        before = self.ledger.read_bytes()

        result = self.command(claim_id)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "status": "booked",
            "claim_id": claim_id,
            "total_cents": large + 4000,
            "receipts": [
                {"receipt_id": "a-rail", "cents": large},
                {"receipt_id": "b-meal", "cents": 2000},
                {"receipt_id": "z-meal", "cents": 2000},
            ],
        })
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_absent_claim_is_a_successful_lookup_in_an_initialized_ledger(self):
        self.book("booked", (Receipt("zero", 0),))
        result = self.command("missing")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"status": "not_found", "claim_id": "missing"})
        self.assertEqual(lookup_claim(self.ledger, "booked")["status"], "booked")

    def test_blank_claim_id_is_an_input_error(self):
        ledger_totals(self.ledger)
        for value in ("", " \t "):
            with self.subTest(claim_id=value):
                self.assert_command_fails(value)

    def test_missing_database_is_an_error_and_stays_missing(self):
        self.assert_command_fails("claim")
        self.assertFalse(self.ledger.exists())

    def test_missing_table_is_an_error_and_leaves_existing_schema_intact(self):
        with closing(sqlite3.connect(self.ledger)) as db:
            db.execute("CREATE TABLE other (value TEXT)")
        before = self.ledger.read_bytes()
        self.assert_command_fails("claim")
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_unreadable_database_is_an_error(self):
        self.ledger.write_bytes(b"This file is not a SQLite database.")
        self.assert_command_fails("claim")

    def test_uncommitted_rows_are_hidden_and_wal_commits_are_visible(self):
        ledger_totals(self.ledger)
        with closing(sqlite3.connect(self.ledger)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.executemany(
                "INSERT INTO booked_receipts (receipt_id, claim_id, cents) VALUES (?, ?, ?)",
                [("bus", "trip", "175"), ("taxi", "trip", "600")],
            )
            self.assertEqual(lookup_claim(self.ledger, "trip"), {
                "status": "not_found", "claim_id": "trip",
            })
            writer.commit()
            self.assertEqual(lookup_claim(self.ledger, "trip"), {
                "status": "booked",
                "claim_id": "trip",
                "total_cents": 775,
                "receipts": [
                    {"receipt_id": "bus", "cents": 175},
                    {"receipt_id": "taxi", "cents": 600},
                ],
            })


if __name__ == "__main__":
    unittest.main()
