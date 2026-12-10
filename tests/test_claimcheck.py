"""Exercise the public command with a small, synthetic filing and no downloads."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
URL = "https://issuer.example/earnings/2024"


class ClaimCheckCLI(unittest.TestCase):
    def setUp(self):
        self.cell = {
            "id": "revenue-annual",
            "issuer": "EXAMPLE",
            "metric": "revenue",
            "fiscal_year": 2024,
            "period": "FY",
            "amount": "1250",
            "unit": "USD million",
            "row_label": "Net sales",
            "column_label": "Twelve months ended December 31, 2024",
        }
        self.evidence = {"source_url": URL, "cells": [self.cell]}
        self.claim = {
            "issuer": "EXAMPLE",
            "metric": "revenue",
            "fiscal_year": 2024,
            "period": "FY",
            "amount": "1.25",
            "unit": "USD billion",
            "citation": {"source_url": URL, "cell_id": "revenue-annual"},
        }

    def check(self, expected_code, target=None):
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory) / "evidence.json"
            claim = Path(directory) / "claim.json"
            evidence.write_text(json.dumps(self.evidence), encoding="utf-8")
            claim.write_text(json.dumps(self.claim), encoding="utf-8")
            args = [sys.executable, "-m", "claimcheck", "--evidence", str(evidence), "--claim", str(claim)]
            if target is not None:
                target_path = Path(directory) / "target.json"
                target_path.write_text(json.dumps(target), encoding="utf-8")
                args.extend(["--target", str(target_path)])
            result = subprocess.run(
                args,
                cwd=ROOT,
                capture_output=True,
                encoding="utf-8",
                timeout=15,
            )
        self.assertEqual(result.returncode, expected_code, result.stdout + result.stderr)
        if expected_code != 3:
            output = json.loads(result.stdout)
            statuses = {0: "verified", 1: "contradicted", 2: "insufficient_evidence"}
            self.assertEqual(output["status"], statuses[expected_code])
            return output

    def test_equivalent_amount_in_billions_is_verified(self):
        self.check(0)

    def test_independent_annual_target_rejects_a_correctly_cited_quarter(self):
        target = {"issuer": "EXAMPLE", "metric": "revenue", "fiscal_year": 2024, "period": "FY"}
        self.claim["period"] = "Q4"
        self.cell.update(period="Q4", column_label="Three months ended December 31")
        output = self.check(1, target)
        self.assertEqual(output["mismatches"], ["target.period"])
        self.check(0, {**target, "period": "Q4"})

    def test_quarterly_cell_cannot_verify_an_annual_claim_with_the_same_amount(self):
        quarterly = dict(self.cell, id="revenue-q4", period="Q4", column_label="Three months ended December 31")
        self.evidence["cells"].append(quarterly)
        self.claim["citation"]["cell_id"] = "revenue-q4"
        output = self.check(1)
        self.assertIn("period", output["mismatches"])
        self.assertEqual(output["evidence"]["row_label"], "Net sales")
        self.assertEqual(output["evidence"]["column_label"], "Three months ended December 31")

    def test_year_issuer_and_metric_mismatches_are_each_identified(self):
        self.claim.update(fiscal_year=2023, issuer="OTHER", metric="net_income")
        self.assertEqual(set(self.check(1)["mismatches"]), {"fiscal_year", "issuer", "metric"})

    def test_matching_digits_in_the_wrong_unit_are_contradicted(self):
        self.claim.update(amount="1250", unit="USD billion")
        self.assertIn("amount", self.check(1)["mismatches"])

    def test_equal_looking_large_integers_are_not_rounded_to_the_same_value(self):
        self.cell.update(amount="9007199254740992", unit="USD")
        self.claim.update(amount="9007199254740993", unit="USD")
        self.assertIn("amount", self.check(1)["mismatches"])

    def test_subunit_difference_survives_conversion_from_millions(self):
        self.cell.update(amount="1234567890123456789012345678.901", unit="USD million")
        self.claim.update(amount="1234567890123456789012345678.902", unit="USD million")
        self.assertIn("amount", self.check(1)["mismatches"])

    def test_no_citation_is_insufficient(self):
        del self.claim["citation"]
        self.check(2)

    def test_unknown_cell_or_other_document_is_insufficient(self):
        for citation in [
            {"source_url": URL, "cell_id": "not-in-filing"},
            {"source_url": "https://issuer.example/earnings/2023", "cell_id": self.cell["id"]},
        ]:
            with self.subTest(citation=citation):
                self.claim["citation"] = citation
                self.check(2)

    def test_duplicate_cell_id_is_invalid_even_when_one_amount_matches(self):
        self.evidence["cells"].append(dict(self.cell, amount="17"))
        self.check(3)

    def test_invalid_amounts_are_input_errors(self):
        for value in ["NaN", "Infinity", "not a number", False, 1.25]:
            with self.subTest(amount=value):
                self.claim["amount"] = value
                self.check(3)

    def test_boolean_year_is_invalid(self):
        self.claim["fiscal_year"] = True
        self.check(3)


if __name__ == "__main__":
    unittest.main()
