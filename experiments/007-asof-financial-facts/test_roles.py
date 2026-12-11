import json
import unittest

from role_replay import CASES, HERE, METHODS, NOTE, STATEMENT, expand_cells, matches_label, query, replay, select


FULL = METHODS["with_section_and_role"]


class DisclosureRolesTest(unittest.TestCase):
    def setUp(self):
        self.records = json.loads((HERE / "microsoft.json").read_text(encoding="utf-8"))
        self.cells = expand_cells(self.records)

    def test_snapshot_is_fully_located(self):
        self.assertEqual(len(self.cells), 8)
        self.assertEqual(len({(cell["url"], cell["row"], cell["column"]) for cell in self.cells}), 8)
        for cell in self.cells:
            self.assertTrue(cell["url"].endswith("#" + cell["section"]))
            self.assertRegex(cell["html_sha256"], "^[0-9a-f]{64}$")

    def test_selector_reads_changed_source_values(self):
        record = next(record for record in self.records if record["report_edition"] == 2017)
        record["note"]["New Revenue Standard Adjustment"] += 17
        record["note"]["As Adjusted"] += 17
        result = select(expand_cells(self.records), query(2017, section=NOTE, role="adjustment"), FULL)
        self.assertEqual(result["value"], 6638)

    def test_order_does_not_change_any_policy_receipt(self):
        self.assertEqual(replay(self.cells), replay(list(reversed(self.cells))))

    def test_correct_number_with_wrong_citation_fails(self):
        _, _, request, expected = next(case for case in CASES if case[0] == "primary_2018")
        wrong_section = select(self.cells, query(2018, section=NOTE, role="adjusted"), FULL)
        self.assertEqual(wrong_section["value"], expected["value"])
        self.assertFalse(matches_label(wrong_section, expected, request))
        correct = select(self.cells, request, FULL)
        self.assertTrue(matches_label(correct, expected, request))
        correct["evidence"][0] = {**correct["evidence"][0], "column": "2018"}
        self.assertFalse(matches_label(correct, expected, request))

    def test_missing_period_or_unknown_role_returns_no_evidence(self):
        for request in [query(2018, section=STATEMENT, period="2015-07-01/2016-06-30"),
                        query(2017, section=NOTE, role="currency_translation_adjustment")]:
            with self.subTest(request=request):
                self.assertEqual(select(self.cells, request, FULL),
                                 {"status": "no_evidence", "value": None, "evidence": []})

    def test_conflicting_cells_return_ambiguity(self):
        request = query(2017, section=NOTE, role="adjustment")
        original = select(self.cells, request, FULL)["evidence"][0]
        result = select([*self.cells, {**original, "value": original["value"] + 1}], request, FULL)
        self.assertEqual(result["status"], "ambiguous")
        self.assertIsNone(result["value"])
        self.assertEqual(len(result["evidence"]), 2)

    def test_equal_amounts_do_not_disambiguate_locations(self):
        cells = [cell for cell in self.cells if cell["report_edition"] == 2018 and cell["value"] == 96571]
        result = select(cells, query(2018), FULL)
        self.assertEqual(result["status"], "ambiguous")
        self.assertIsNone(result["value"])
        self.assertEqual({cell["section"] for cell in result["evidence"]}, {STATEMENT, NOTE})

    def test_eight_labels_and_ablation_results(self):
        self.assertEqual(replay(self.cells)["matches"],
                         {"edition_period": 1, "with_section": 3, "with_role": 6, "with_section_and_role": 8})


if __name__ == "__main__":
    unittest.main()
