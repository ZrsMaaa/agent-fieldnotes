"""Replay strategies on the same issuer facts; no model, network or third-party library."""

import argparse
import json
from pathlib import Path

from selection import select


HERE = Path(__file__).resolve().parent
METHODS = {
    "end_only_latest": dict(enforce_cutoff=False, enforce_start=False),
    "interval_only_latest": dict(enforce_cutoff=False, enforce_start=True),
    "dated_end_only": dict(enforce_cutoff=True, enforce_start=False),
    "dated_interval": dict(enforce_cutoff=True, enforce_start=True),
}


def load(relative):
    return json.loads((HERE / relative).read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Show every selection with its provenance")
    args = parser.parse_args()
    rows = load("source/facts.json") + load("controls/records.json")
    cases = load("ibm-questions.json") + load("controls/labels.json")
    matches = dict.fromkeys(METHODS, 0)
    receipts = []
    for q in cases:
        expected = q["expected_value"]
        result = {"id": q["id"], "as_of": q["as_of"], "expected": expected, "selections": {}}
        for name, flags in METHODS.items():
            verdict = select(rows, q, **flags)
            correct = verdict["status"] == ("no_evidence" if expected is None else "answered")
            correct = correct and verdict["value"] == expected
            if q.get("expected_accession"):
                correct = correct and {r["accession"] for r in verdict["evidence"]} == {q["expected_accession"]}
            matches[name] += int(correct)
            result["selections"][name] = {**verdict, "matches_label": correct}
        receipts.append(result)
    if matches["dated_interval"] != len(cases):
        raise ValueError(f"Reference policy disagrees with a labelled case: {receipts}")

    old, new = load("microsoft.json")
    # A date filter permits the entire 2017 edition, including its forward-looking note.
    expected_values = (old["income_statement"], old["note"]["As Adjusted"],
                       new["income_statement"], new["note"]["As Previously Reported"])
    if expected_values != (89950, 96571, 96571, 89950):
        raise ValueError(f"Microsoft disclosure roles changed: {expected_values}")
    if args.json:
        print(json.dumps({"cases": receipts, "matches": matches, "microsoft_editions": [old, new]}, indent=2))
    else:
        for name, count in matches.items():
            print(f"{name:24} {count}/{len(cases)}")
        print("Microsoft FY2017, USD millions: FY2017 primary statement 89,950;"
              " same edition's as-adjusted note 96,571; FY2018 comparative 96,571.")


if __name__ == "__main__":
    main()
