"""Run two AG2 agents locally and save the bounded correction handoff."""
import asyncio
import json
from decimal import Decimal
from pathlib import Path

from ag2 import Agent, TextInput
from ag2.events import ModelMessage, ModelRequest, ModelResponse
from ag2.testing import TestConfig

from replay import CITATION, MILLIONS


# Snapshot of two net-sales cells and their fiscal year-end dates.
SALES_ROWS = [
    {"period_end": "2024-09-28", "usd_million": "391035"},
    {"period_end": "2023-09-30", "usd_million": "383285"},
]


class RuleConfig(TestConfig):
    """Adapt a local function to the AG2 model interface for this offline exercise."""

    def __init__(self, rule):
        super().__init__()
        self.rule = rule

    def create(self):
        async def respond(messages, context, **kwargs):
            request = next(event for event in reversed(messages) if isinstance(event, ModelRequest))
            prompt = next(part.content for part in request.parts if isinstance(part, TextInput))
            message = ModelMessage(json.dumps(self.rule(json.loads(prompt))))
            await context.send(message)
            return ModelResponse(message)

        return respond


def extract(job):
    # Fault injection selects the adjacent year only on the initial attempt.
    year = job["requested_year"] if job["kind"] == "revise" else job["first_year"]
    row = next(row for row in job["table"] if row["period_end"].startswith(str(year)))
    return {"year": year, "amount": row["usd_million"], "unit": "USD million", "citation": CITATION}


def review(job):
    claim = job["candidate"]
    year = job["requested_year"]
    checks = {
        "fiscal_year": claim["year"] == year,
        "amount_in_usd_million": claim["unit"] == "USD million" and Decimal(claim["amount"]) == MILLIONS[year],
        "filing_table_and_row": claim["citation"] == CITATION,
    }
    failed = [name for name, passed in checks.items() if not passed]
    return {"decision": "revise" if failed else "accept", "failed_checks": failed}


async def exchange(first_year):
    researcher = Agent("researcher", config=RuleConfig(extract))
    reviewer = Agent("reviewer", config=RuleConfig(review))
    trace = []
    order = {"kind": "extract", "first_year": first_year, "requested_year": 2024, "table": SALES_ROWS}
    for _ in range(2):
        candidate = json.loads((await researcher.ask(json.dumps(order))).body)
        trace.append({"from": "researcher", "to": "reviewer", "candidate": candidate})
        check = {"requested_year": order["requested_year"], "candidate": candidate}
        verdict = json.loads((await reviewer.ask(json.dumps(check))).body)
        trace.append({"from": "reviewer", "to": "researcher", **verdict})
        if verdict["decision"] == "accept":
            return trace
        order = {**order, "kind": verdict["decision"], "feedback": verdict["failed_checks"]}
    raise RuntimeError("The reviewer did not approve within two attempts")


async def main():
    control = await exchange(2024)
    wrong_column = await exchange(2023)
    assert [m["decision"] for m in control if "decision" in m] == ["accept"]
    assert [m["decision"] for m in wrong_column if "decision" in m] == ["revise", "accept"]
    assert wrong_column[1]["failed_checks"] == ["fiscal_year", "amount_in_usd_million"]
    result = {"real_model_calls": 0, "correct_first_column": control, "wrong_first_column": wrong_column}
    Path(__file__).with_name("handoff.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print("correct column:", len(control), "messages; adjacent-year fault:", len(wrong_column), "messages")


if __name__ == "__main__":
    asyncio.run(main())
