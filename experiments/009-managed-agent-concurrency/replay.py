"""Exercise overlapping managed-agent calls with offline models and real smolagents."""

import argparse
import json
import re
from importlib.metadata import version
from pathlib import Path
from threading import Event
from typing import ClassVar

from smolagents import ChatMessage, Model, Tool, ToolCallingAgent
from smolagents.agents import ToolOutput
from smolagents.models import (
    ChatMessageToolCall,
    ChatMessageToolCallFunction,
    MessageRole,
)

YEARS = (2024, 2023)
MODES = ("serial_shared", "parallel_shared", "parallel_distinct", "parallel_factory")


def replay_cells(path):
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    return {
        cell["fiscal_year"]: {
            "source_cell": cell["id"],
            "issuer": cell["issuer"],
            "fiscal_year": cell["fiscal_year"],
            "amount": cell["amount"],
            "unit": cell["unit"],
        }
        for cell in document["cells"]
        if cell["metric"] == "revenue"
        and cell["period"] == "FY"
        and cell["fiscal_year"] in YEARS
    }


def call(call_id, name, **arguments):
    return ChatMessageToolCall(
        id=call_id,
        type="function",
        function=ChatMessageToolCallFunction(name=name, arguments=arguments),
    )


def answer(*calls):
    return ChatMessage(role=MessageRole.ASSISTANT, tool_calls=list(calls))


def latest_text(messages, role):
    for message in reversed(messages):
        if message.role == role:
            return message.content[0]["text"]
    return ""


def requested_year(task):
    return int(re.search(r"requested_fiscal_year=(\d{4})", task).group(1))


class Schedule:
    """Hold A's first model call until B's entire delegation has returned."""

    def __init__(self, enabled):
        self.enabled = enabled
        self.a_started = Event()
        self.b_returned = Event()

    @staticmethod
    def wait(event, stage):
        if not event.wait(timeout=15):
            raise RuntimeError(f"Replay overlap timed out at {stage}")


class AvailableYears(Tool):
    name = "available_years"
    description = "Return the fiscal years in the source."
    inputs: ClassVar[dict[str, dict[str, str | bool | type]]] = {}
    output_type = "string"

    def __init__(self, cells):
        super().__init__()
        self.cells = cells

    def forward(self):
        return json.dumps(sorted(self.cells))


class ReadRevenue(Tool):
    name = "read_revenue"
    description = "Read the original annual revenue cell for a fiscal year."
    inputs: ClassVar[dict[str, dict[str, str | bool | type]]] = {
        "year": {"type": "integer", "description": "Requested fiscal year."}
    }
    output_type = "string"

    def __init__(self, cells):
        super().__init__()
        self.cells = cells

    def forward(self, year: int) -> str:
        return json.dumps(self.cells[year])


class LookupModel(Model):
    def __init__(self, schedule):
        super().__init__(model_id="offline-lookup")
        self.schedule = schedule

    def generate(self, messages, **kwargs):
        year = requested_year(latest_text(messages, MessageRole.USER))
        observation = latest_text(messages, MessageRole.TOOL_RESPONSE)
        if not observation:
            if self.schedule.enabled and year == YEARS[0]:
                self.schedule.a_started.set()
                self.schedule.wait(self.schedule.b_returned, "first model call")
            return answer(call("list", "available_years"))

        result = json.loads(observation.removeprefix("Observation:\n"))
        if isinstance(result, list):
            if year not in result:
                raise ValueError(f"Fiscal year {year} missing from source")
            return answer(call("read", "read_revenue", year=year))
        return answer(
            call("return", "final_answer", answer="CELL=" + json.dumps(result))
        )


class ManagerModel(Model):
    def __init__(self, names):
        super().__init__(model_id="offline-manager")
        self.names = names
        self.received_cells = []

    def generate(self, messages, **kwargs):
        observation = latest_text(messages, MessageRole.TOOL_RESPONSE)
        if observation:
            self.received_cells = extract_cells(observation)
            return answer(call("finish", "final_answer", answer=observation))
        return answer(
            *(
                call(
                    f"lookup-{year}",
                    name,
                    task=f"Look up revenue for requested_fiscal_year={year}",
                )
                for year, name in zip(YEARS, self.names, strict=True)
            )
        )


class Manager(ToolCallingAgent):
    def __init__(self, schedule, **kwargs):
        super().__init__(**kwargs)
        self.schedule = schedule

    def execute_tool_call(self, tool_name, arguments):
        if (
            self.schedule.enabled
            and tool_name != "final_answer"
            and requested_year(arguments["task"]) == YEARS[1]
        ):
            self.schedule.wait(self.schedule.a_started, "second delegation")
            try:
                return super().execute_tool_call(tool_name, arguments)
            finally:
                self.schedule.b_returned.set()
        return super().execute_tool_call(tool_name, arguments)


def extract_cells(report):
    return [json.loads(match) for match in re.findall(r"CELL=(\{[^\n]*?\})", report)]


def run_case(mode, cells, delegate_class=None):
    if mode not in MODES or set(cells) != set(YEARS):
        raise ValueError("Unknown mode or missing source cells")
    schedule = Schedule(enabled=mode != "serial_shared")
    names = ["lookup", "lookup_other" if mode == "parallel_distinct" else "lookup"]
    description = "Find the annual revenue source cell for a requested year."

    def make_child(name="lookup"):
        return ToolCallingAgent(
            name=name,
            description=description,
            tools=[AvailableYears(cells), ReadRevenue(cells)],
            model=LookupModel(schedule),
            max_steps=12,
            verbosity_level=-1,
        )

    tools = []
    children = []
    if mode == "parallel_factory":
        if delegate_class is None:
            from isolated_delegate import IsolatedDelegate

            delegate_class = IsolatedDelegate
        tools.append(
            delegate_class(
                name=names[0], description=description, make_agent=make_child
            )
        )
    else:
        children = [make_child(name) for name in dict.fromkeys(names)]
    model = ManagerModel(names)
    manager = Manager(
        schedule,
        tools=tools,
        managed_agents=children,
        model=model,
        max_tool_threads=2 if schedule.enabled else 1,
        max_steps=2,
        verbosity_level=-1,
    )
    observed = {}
    for output in manager.run("Look up both annual revenue cells.", stream=True):
        if isinstance(output, ToolOutput) and not output.is_final_answer:
            (cell,) = extract_cells(output.observation)
            observed[output.id] = cell
    # The release appends tool observations to the manager's memory in sorted call-ID order.
    if model.received_cells != [observed[key] for key in sorted(observed)]:
        raise AssertionError(
            "Parent model input differs from the stream of parent tool outputs"
        )
    return observed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        type=Path,
        default=Path(__file__).resolve().parent.parent
        / "006-claim-check"
        / "apple.json",
    )
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--mode", choices=MODES, action="append")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    cells = replay_cells(args.source)
    summary = {}
    for mode in args.mode or MODES:
        for _ in range(args.repeat):
            observed = run_case(mode, cells)
            expected = {f"lookup-{year}": cells[year] for year in YEARS}
            if mode == "parallel_shared":
                expected["lookup-2024"] = cells[2023]
            if observed != expected:
                raise AssertionError(f"{mode}: {observed!r} != {expected!r}")
        summary[mode] = observed
    print(
        json.dumps(
            {
                "smolagents": version("smolagents"),
                "repeats_per_mode": args.repeat,
                "parent_receipts": summary,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
