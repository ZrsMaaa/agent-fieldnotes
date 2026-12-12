"""Exercise overlapping managed-agent calls with offline models and real smolagents."""

import argparse
import json
import re
from ast import literal_eval
from pathlib import Path
from threading import Event
from typing import ClassVar

from smolagents import ChatMessage, Model, Tool, ToolCallingAgent, __version__
from smolagents.agents import ToolOutput
from smolagents.memory import FinalAnswerStep
from smolagents.models import (
    ChatMessageToolCall,
    ChatMessageToolCallFunction,
    MessageRole,
)

YEARS = (2024, 2023)
MODES = ("serial_shared", "parallel_shared", "parallel_distinct", "parallel_factory")
SOURCE = Path(__file__).resolve().parent.parent / "006-claim-check" / "apple.json"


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
    def __init__(self, workers_by_year):
        super().__init__(model_id="offline-manager")
        self.workers_by_year = workers_by_year
        self.received_cells = {}

    def generate(self, messages, **kwargs):
        observation = latest_text(messages, MessageRole.TOOL_RESPONSE)
        if observation:
            calls = latest_text(messages, MessageRole.TOOL_CALL)
            # smolagents renders its tool-call list as a Python literal in this message.
            parsed_calls = (
                literal_eval(calls.removeprefix("Calling tools:\n")) if calls else []
            )
            call_ids = [item.get("id") for item in parsed_calls]
            reported_cells = extract_cells(observation)
            if all(call_ids) and len(set(call_ids)) == len(call_ids) == len(
                reported_cells
            ):
                self.received_cells = dict(zip(call_ids, reported_cells, strict=True))
            else:
                self.received_cells = None
            return answer(call("finish", "final_answer", answer=observation))
        return answer(
            *(
                call(
                    f"lookup-{year}",
                    name,
                    task=f"Look up revenue for requested_fiscal_year={year}",
                )
                for year, name in self.workers_by_year.items()
            )
        )


class ScheduledLookup(ToolCallingAgent):
    def __init__(self, schedule, **kwargs):
        super().__init__(**kwargs)
        self.schedule = schedule

    def __call__(self, task, **kwargs):
        if self.schedule.enabled and requested_year(task) == YEARS[1]:
            self.schedule.wait(self.schedule.a_started, "second delegation")
            try:
                return super().__call__(task, **kwargs)
            finally:
                self.schedule.b_returned.set()
        return super().__call__(task, **kwargs)


def extract_cells(report):
    return [json.loads(match) for match in re.findall(r"CELL=(\{[^\n]*?\})", report)]


def collect_case(mode, cells, delegate_class=None, *, on_worker_final=None):
    """Return the stream and model input maps, with None for an unpairable map."""
    if mode not in ("single", *MODES) or set(cells) != set(YEARS):
        raise ValueError("Unknown mode or missing source cells")
    schedule = Schedule(enabled=mode.startswith("parallel_"))
    workers = {YEARS[0]: "lookup"}
    if mode != "single":
        workers[YEARS[1]] = "lookup_other" if mode == "parallel_distinct" else "lookup"
    description = "Find the annual revenue source cell for a requested year."

    def make_child(name="lookup"):
        return ScheduledLookup(
            schedule,
            name=name,
            description=description,
            tools=[AvailableYears(cells), ReadRevenue(cells)],
            model=LookupModel(schedule),
            step_callbacks={FinalAnswerStep: on_worker_final}
            if on_worker_final is not None
            else None,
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
                name="lookup", description=description, make_agent=make_child
            )
        )
    else:
        children = [make_child(name) for name in dict.fromkeys(workers.values())]
    model = ManagerModel(workers)
    manager = ToolCallingAgent(
        tools=tools,
        managed_agents=children,
        model=model,
        max_tool_threads=2 if schedule.enabled else 1,
        max_steps=2,
        verbosity_level=-1,
    )
    observed = {}
    stream_valid = True
    for output in manager.run(
        "Look up the requested annual revenue cells.", stream=True
    ):
        if isinstance(output, ToolOutput) and not output.is_final_answer:
            receipt_cells = extract_cells(output.observation)
            if not output.id or output.id in observed or len(receipt_cells) != 1:
                stream_valid = False
            else:
                observed[output.id] = receipt_cells[0]
    return (observed if stream_valid else None), model.received_cells


def run_case(mode, cells, delegate_class=None, *, on_worker_final=None):
    observed, received = collect_case(
        mode, cells, delegate_class, on_worker_final=on_worker_final
    )
    if observed is None or received is None:
        raise ValueError("Parent tool call IDs and cells cannot be paired one-to-one")
    if received != observed:
        raise AssertionError(
            "Parent model input differs from the stream of parent tool outputs"
        )
    return observed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        type=Path,
        default=SOURCE,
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
                "smolagents": __version__,
                "repeats_per_mode": args.repeat,
                "parent_receipts": summary,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
