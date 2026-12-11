"""Replay eight disclosure-role questions against Microsoft annual report cells."""

import argparse
import json
from pathlib import Path


HERE = Path(__file__).resolve().parent
FY17 = "2016-07-01/2017-06-30"
UNIT = "USD million"
STATEMENT = "income-statements"
NOTE = "accounting-policies"
NOTE_ROLES = {
    "As Reported": "original",
    "As Previously Reported": "original",
    "New Revenue Standard Adjustment": "adjustment",
    "As Adjusted": "adjusted",
    "As Restated": "adjusted",
}
METHODS = {
    "edition_period": (),
    "with_section": ("section",),
    "with_role": ("role",),
    "with_section_and_role": ("section", "role"),
}


def expand_cells(records):
    cells = []
    for record in records:
        common = {key: record[key] for key in ("report_edition", "period", "unit", "html_sha256")}
        url = record["source_url"]
        period_end_year = record["period"].split("/")[1][:4]
        cells.append({**common, "section": STATEMENT, "row": "Total revenue", "column": period_end_year,
                      "role": "primary", "value": record["income_statement"], "url": f"{url}#{STATEMENT}"})
        for column, value in record["note"].items():
            cells.append({**common, "section": NOTE, "row": "Revenue", "column": column,
                          "role": NOTE_ROLES[column], "value": value, "url": f"{url}#{NOTE}"})
    return cells


def select(cells, query, extra_filters):
    fields = ["report_edition", "period", "unit"]
    fields.extend(key for key in extra_filters if key in query)
    matches = [cell for cell in cells if all(cell[key] == query[key] for key in fields)]
    matches.sort(key=lambda cell: (cell["url"], cell["row"], cell["column"], cell["value"]))
    if len(matches) == 1:
        return {"status": "answered", "value": matches[0]["value"], "evidence": matches}
    status = "ambiguous" if matches else "no_evidence"
    return {"status": status, "value": None, "evidence": matches}


def query(edition, **filters):
    return {"report_edition": edition, "period": FY17, "unit": UNIT, **filters}


def answer(value, url, row, column):
    return {"status": "answered", "value": value, "url": url, "row": row, "column": column}


# Transcribed answer keys. The selector receives only the structured query.
AR17 = "https://www.microsoft.com/investor/reports/ar17/index.html"
AR18 = "https://www.microsoft.com/investor/reports/ar18/index.html"
CASES = [
    ("primary_2017", "What FY2017 revenue does the 2017 income statement show?",
     query(2017, section=STATEMENT), answer(89950, AR17 + "#income-statements", "Total revenue", "2017")),
    ("adjustment_2017", "In the 2017 accounting policies note, what adjustment is attributable to the new revenue standard for FY2017?",
     query(2017, section=NOTE, role="adjustment"),
     answer(6621, AR17 + "#accounting-policies", "Revenue", "New Revenue Standard Adjustment")),
    ("adjusted_2017", "What adjusted FY2017 revenue does the 2017 accounting policies note give?",
     query(2017, section=NOTE, role="adjusted"), answer(96571, AR17 + "#accounting-policies", "Revenue", "As Adjusted")),
    ("primary_2018", "What FY2017 comparative revenue does the 2018 income statement show?",
     query(2018, section=STATEMENT), answer(96571, AR18 + "#income-statements", "Total revenue", "2017")),
    ("previous_2018", "What does the 2018 accounting policies note say was previously reported for FY2017 revenue?",
     query(2018, section=NOTE, role="original"), answer(89950, AR18 + "#accounting-policies", "Revenue", "As Previously Reported")),
    ("restated_2018", "What restated FY2017 revenue does the 2018 accounting policies note give?",
     query(2018, section=NOTE, role="adjusted"), answer(96571, AR18 + "#accounting-policies", "Revenue", "As Restated")),
    ("absent_currency_adjustment", "What separate currency-translation adjustment to FY2017 revenue is shown in the 2017 note's revenue reconciliation?",
     query(2017, section=NOTE, role="currency_translation_adjustment"), {"status": "no_evidence"}),
    ("unspecified_basis", "What is FY2017 revenue in the 2017 annual report?",
     query(2017), {"status": "ambiguous"}),
]


def matches_label(result, expected, request):
    if result["status"] != expected["status"]:
        return False
    if result["status"] != "answered":
        return result["value"] is None
    if len(result["evidence"]) != 1 or result["value"] != expected["value"]:
        return False
    cell = result["evidence"][0]
    return (all(cell[key] == expected[key] for key in ("value", "url", "row", "column"))
            and all(cell[key] == request[key] for key in ("report_edition", "period", "unit")))


def replay(cells):
    counts = dict.fromkeys(METHODS, 0)
    receipts = []
    for case_id, question, request, expected in CASES:
        selections = {}
        for name, filters in METHODS.items():
            result = select(cells, request, filters)
            passed = matches_label(result, expected, request)
            counts[name] += int(passed)
            selections[name] = {**result, "matches_label": passed}
        receipts.append({"id": case_id, "question": question, "query": request,
                         "expected": expected, "selections": selections})
    return {"cases": receipts, "matches": counts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Print each policy's matching cells and provenance")
    args = parser.parse_args()
    records = json.loads((HERE / "microsoft.json").read_text(encoding="utf-8"))
    results = replay(expand_cells(records))
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for name, count in results["matches"].items():
            print(f"{name:24} {count}/{len(CASES)}")
    if results["matches"]["with_section_and_role"] != len(CASES):
        raise SystemExit("Reference selector disagrees with the independent labels")


if __name__ == "__main__":
    main()
