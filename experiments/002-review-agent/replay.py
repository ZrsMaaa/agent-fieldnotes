"""Offline financial-answer fixture using the public AG2 1.4.1 evaluation API."""
import asyncio
import json
from decimal import Decimal
from importlib.metadata import version
from pathlib import Path

from ag2 import Agent
from ag2.eval import Suite, Task, run_agent, scorer
from ag2.testing import TestConfig


FILING = "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm"
TABLE = "Consolidated Statements of Operations"
ROW = "Total net sales"
MILLIONS = {2024: Decimal("391035"), 2023: Decimal("383285")}
SCALES = {"USD million": Decimal(1), "USD billion": Decimal(1000)}
CITATION = {"url": FILING, "table": TABLE, "row": ROW}
VALID = dict(year=2024, amount="391035", unit="USD million", citation=CITATION)
PRIOR = dict(VALID, year=2023, amount="383285")
CASES = [
    ("correct_2024", 2024, VALID, True),
    ("correct_2023", 2023, PRIOR, True),
    ("previous_year_answer", 2024, PRIOR, False),
    ("wrong_year_same_digits", 2024, dict(VALID, year=2023), False),
    ("wrong_unit", 2024, dict(VALID, unit="USD billion"), False),
    ("missing_source", 2024, dict(VALID, citation=None), False),
    ("unrelated_row_in_same_filing", 2024, dict(VALID, citation=dict(CITATION, row="Net income")), False),
    ("equivalent_in_billions", 2024, dict(VALID, unit="USD billion", amount="391.035"), True),
]


@scorer
def digits_only(outputs, reference_outputs):
    return Decimal(outputs["content"]["amount"]) == Decimal(reference_outputs["millions"])


@scorer
def year_unit_and_citation(outputs, reference_outputs):
    answer = outputs["content"]
    scale = SCALES.get(answer["unit"])
    return (
        answer["year"] == reference_outputs["year"]
        and scale is not None
        and Decimal(answer["amount"]) * scale == Decimal(reference_outputs["millions"])
        and answer["citation"] == CITATION
    )


async def main():
    tasks = []
    cassettes = {}
    fixtures = {}
    for case_id, requested_year, answer, expected in CASES:
        question = f"What were Apple's total net sales in fiscal {requested_year}? Cite the filing table and row."
        reference = {"year": requested_year, "millions": str(MILLIONS[requested_year])}
        tasks.append(Task(task_id=case_id, inputs={"input": question}, reference_outputs=reference))
        cassettes[case_id] = TestConfig(json.dumps(answer))
        fixtures[case_id] = {"question": question, "scripted_answer": answer, "should_accept": expected}

    report = await run_agent(
        Suite(tasks, name="Apple net sales"),
        agent=Agent("analyst"),
        model_config=cassettes,
        scorers=[digits_only, year_unit_and_citation],
        concurrency=1,
    )
    assert report.aggregates.errors == 0
    assert len(report.tasks) == len(CASES)
    for entry in report.tasks:
        verdicts = {item.key: item.score for item in entry.feedback}
        assert all(type(verdicts[key]) is bool for key in ("digits_only", "year_unit_and_citation"))
        fixtures[entry.task.task_id]["accept"] = verdicts

    correct = {
        key: sum(row["accept"][key] == row["should_accept"] for row in fixtures.values())
        for key in ("digits_only", "year_unit_and_citation")
    }
    assert correct["year_unit_and_citation"] == len(CASES)
    output = {
        "framework": f"ag2 {version('ag2')}",
        "source": FILING,
        "fixture_count": len(CASES),
        "agreement_with_authored_labels": correct,
        "real_model_calls": 0,
        "fixtures": fixtures,
    }
    Path(__file__).with_name("results.json").write_text(
        json.dumps(output, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({key: output[key] for key in output if key != "fixtures"}, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
