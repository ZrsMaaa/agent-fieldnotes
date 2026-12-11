"""Invariants for day-level queries over comparable, primary-statement facts."""

import unittest

from selection import select


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(issuer="EX", concept="net sales", unit="USD million", start="2023-01-01",
                        end="2023-03-31", filed="2023-04-18", accession="original", value="10",
                        source_url="https://example.org/q1")
        self.q = {k: self.row[k] for k in ("issuer", "concept", "unit", "start", "end")}
        self.q["as_of"] = "2023-04-18"

    def test_future_filings_never_change_previous_receipt(self):
        later = dict(self.row, filed="2024-01-01", accession="updated", value="12")
        original = select([self.row], self.q)
        self.assertEqual(original["value"], "10")
        self.assertEqual(select([later, self.row], self.q), original)
        self.assertEqual(select([self.row, later], dict(self.q, as_of=later["filed"]))["value"], "12")

    def test_no_visible_filing_means_no_evidence_in_this_ledger(self):
        self.assertEqual(select([self.row], dict(self.q, as_of="2023-04-17"))["status"], "no_evidence")

    def test_different_period_entity_currency_or_metric_cannot_replace_evidence(self):
        for key, value in [("start", "2022-10-01"), ("issuer", "OTHER"), ("end", "2023-03-30"),
                           ("unit", "EUR million"), ("concept", "gross profit")]:
            with self.subTest(key=key):
                self.assertEqual(select([dict(self.row, **{key: value})], self.q)["status"], "no_evidence")

    def test_disagreeing_same_day_disclosures_are_ambiguous_under_permutation(self):
        rival = dict(self.row, accession="amendment", value="12")
        result = select([rival, self.row], self.q)
        self.assertEqual(result["status"], "ambiguous")
        self.assertIsNone(result["value"])
        self.assertEqual(result, select([self.row, rival], self.q))

    def test_matching_same_day_values_preserve_both_sources(self):
        second = dict(self.row, accession="also-published", value="10.00")
        result = select([self.row, second], self.q)
        self.assertEqual(result["status"], "answered")
        self.assertEqual(len(result["evidence"]), 2)

    def test_reject_reversed_or_malformed_query_dates(self):
        for field, value in [("start", "2024-01-01"), ("as_of", "20230418")]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                select([self.row], dict(self.q, **{field: value}))


if __name__ == "__main__":
    unittest.main()
