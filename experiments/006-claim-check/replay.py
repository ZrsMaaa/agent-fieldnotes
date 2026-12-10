"""Replay a recorded model reading and deliberate fault controls through the CLI."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def read(path):
    return json.loads((HERE / path).read_text(encoding="utf-8"))


def run_case(name, evidence, target, claim, expected):
    with tempfile.TemporaryDirectory() as temp:
        paths = []
        for label, obj in (("target", target), ("claim", claim)):
            path = Path(temp) / (label + ".json")
            path.write_text(json.dumps(obj), encoding="utf-8")
            paths.extend(["--" + label, str(path)])
        run = subprocess.run(
            [sys.executable, "-m", "claimcheck", "--evidence", str(HERE / evidence), *paths],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
    verdict = json.loads(run.stdout)
    if (run.returncode, verdict["status"], verdict["mismatches"]) != expected:
        raise ValueError(f"{name}: {verdict}")
    return {"case": name, "status": verdict["status"], "mismatches": verdict["mismatches"]}


def main():
    answers = read("model-answers.json")
    annual = {"issuer": "AMZN", "metric": "revenue", "fiscal_year": 2024, "period": "FY"}
    quarter = dict(annual, fiscal_year=2023, period="Q4")
    evidence = "new-issuer/evidence.json"
    ok = (0, "verified", [])
    original = [
        run_case("2024 annual revenue in billions", evidence, annual, answers[0], ok),
        run_case("2023 fourth-quarter revenue in millions", evidence, quarter, answers[1], ok),
    ]
    if answers[2] != {"abstain": True} or any(
        c["metric"] == "operating_expenses" for c in read(evidence)["cells"]
    ):
        raise ValueError("The expenses question has no supporting row in this excerpt")
    original.append({"case": "operating expenses absent from excerpt", "observation": "model_abstained"})

    missing = {**answers[0], "citation": {**answers[0]["citation"], "cell_id": "unlisted-cell"}}
    wrong_cell = {**answers[0], "amount": "187.792",
                  "citation": {**answers[0]["citation"], "cell_id": "ops-r8-c6"}}
    ms_target = dict(annual, issuer="MSFT")
    ms = {**ms_target, "amount": "245122", "unit": "USD million",
          "citation": {"source_url": read("microsoft.json")["source_url"], "cell_id": "revenue-1"}}
    controls = [
        run_case("annual claim with quarterly Amazon evidence", evidence, annual, wrong_cell,
                 (1, "contradicted", ["period"])),
        run_case("correct Amazon amount but unknown citation", evidence, annual, missing,
                 (2, "insufficient_evidence", [])),
        run_case("Apple Q4 answer to an annual question", "apple.json", read("annual-question.json"),
                 read("quarter-answer.json"), (1, "contradicted", ["target.period"])),
        run_case("Microsoft annual column first", "microsoft.json", ms_target, ms, ok),
    ]
    print(json.dumps({"model_observations": original, "authored_controls": controls}, indent=2))


if __name__ == "__main__":
    main()
