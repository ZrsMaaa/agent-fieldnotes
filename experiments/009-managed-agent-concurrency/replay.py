"""Run two concurrent annual revenue lookups through one IsolatedDelegate."""

import argparse
import ast
import json
import re
from pathlib import Path
from threading import Barrier

from smolagents import ChatMessage, Model, Tool, ToolCallingAgent
from smolagents.agents import ToolOutput
from smolagents.memory import FinalAnswerStep
from smolagents.models import ChatMessageToolCall, ChatMessageToolCallFunction, MessageRole

from isolated_delegate import IsolatedDelegate


SOURCE = Path(__file__).resolve().parents[1] / "006-claim-check" / "apple.json"
YEARS = (2024, 2023)


def call(call_id, name, **arguments):
    return ChatMessageToolCall(
        id=call_id,
        type="function",
        function=ChatMessageToolCallFunction(name=name, arguments=arguments),
    )


def answer(*calls):
    return ChatMessage(role=MessageRole.ASSISTANT, tool_calls=list(calls))


def latest_text(messages, role):
    return next((m.content[0]["text"] for m in reversed(messages) if m.role == role), "")


def read_reports(text):
    return [json.loads(line.removeprefix("CELL=")) for line in text.splitlines() if line.startswith("CELL=")]


class ReadRevenue(Tool):
    name = "read_revenue"
    description = "Read Apple's annual net sales for the given fiscal year."
    inputs = {"year": {"type": "integer", "description": "Fiscal year."}}
    output_type = "string"

    def __init__(self, cells, both_reading):
        super().__init__()
        self.cells = cells
        self.both_reading = both_reading

    def forward(self, year: int) -> str:
        # Each lookup must reach the source before either lookup returns.
        self.both_reading.wait(timeout=15)
        return json.dumps(self.cells[year])


class LookupModel(Model):
    def generate(self, messages, **kwargs):
        result = latest_text(messages, MessageRole.TOOL_RESPONSE)
        if result:
            cell = json.loads(result.removeprefix("Observation:\n"))
            return answer(call("report", "final_answer", answer="CELL=" + json.dumps(cell)))
        task = latest_text(messages, MessageRole.USER)
        year = int(re.search(r"\bFY(\d{4})\b", task).group(1))
        return answer(call("read", "read_revenue", year=year))


class ManagerModel(Model):
    def __init__(self):
        super().__init__()
        self.received = {}

    def generate(self, messages, **kwargs):
        reports = latest_text(messages, MessageRole.TOOL_RESPONSE)
        if reports:
            # In 1.26.0 the call IDs and their ordered observations arrive in two messages.
            actions = latest_text(messages, MessageRole.TOOL_CALL).removeprefix("Calling tools:\n")
            ids = [entry["id"] for entry in ast.literal_eval(actions)]
            self.received = dict(zip(ids, read_reports(reports), strict=True))
            return answer(call("finish", "final_answer", answer="Both lookups complete."))
        requests = [
            call(f"lookup-{year}", "lookup", task=f"Find FY{year} annual net sales.")
            for year in YEARS
        ]
        return answer(*requests)


def run_case(cells):
    both_reading = Barrier(len(YEARS))

    def make_agent():
        return ToolCallingAgent(
            name="lookup", description=ReadRevenue.description,
            tools=[ReadRevenue(cells, both_reading)], model=LookupModel(),
            max_steps=2, verbosity_level=-1,
        )

    model = ManagerModel()
    manager = ToolCallingAgent(
        tools=[IsolatedDelegate("lookup", ReadRevenue.description, make_agent)],
        model=model, max_tool_threads=2, max_steps=2, verbosity_level=-1,
    )
    observed = {}
    final_answer = None
    for event in manager.run("Find annual net sales for both years.", stream=True):
        if isinstance(event, ToolOutput) and not event.is_final_answer:
            if event.id in observed:
                raise AssertionError(f"Duplicate parent tool output for {event.id}")
            (cell,) = read_reports(event.observation)
            observed[event.id] = cell
        elif isinstance(event, FinalAnswerStep):
            final_answer = event.output
    expected = {f"lookup-{year}": cells[year] for year in YEARS}
    if observed != expected or model.received != expected:
        raise AssertionError(f"Expected {expected}, streamed {observed}, model received {model.received}")
    if final_answer != "Both lookups complete.":
        raise AssertionError(f"Unexpected manager result: {final_answer!r}")
    return observed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    document = json.loads(SOURCE.read_text(encoding="utf-8"))
    cells = {
        cell["fiscal_year"]: {key: cell[key] for key in ("fiscal_year", "id", "amount", "unit")}
        for cell in document["cells"]
        if cell["issuer"] == "AAPL" and cell["metric"] == "revenue" and cell["period"] == "FY"
    }
    for _ in range(args.repeat):
        observed = run_case(cells)
    print(f"{args.repeat} batch(es) matched in the parent tool stream and next model input.")
    for call_id, cell in sorted(observed.items(), reverse=True):
        print(f"{call_id} -> FY{cell['fiscal_year']} {cell['id']} {cell['amount']} {cell['unit']}")


if __name__ == "__main__":
    main()
