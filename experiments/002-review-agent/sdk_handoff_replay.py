"""Resume a financial review through the OpenAI Agents SDK with scripted local models."""

import argparse
import asyncio
from importlib.metadata import version
import json
from multiprocessing import get_context
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from agents import Agent, RunConfig, Runner, RunState, UserError, function_tool, handoff
from agents.extensions.handoff_filters import remove_all_tools
from agents.testing import ScriptedModel, assistant_message, function_call

from review_store import ReviewStore
from sdk_model_input import make_reviewer_filter

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from claimcheck import verify


SDK_VERSION = "0.27.0"
RESTORE_ERROR = "RunState completed tool invocation does not match a restored tool call and output."
TASK = "apple-fy2024-sales"
READ_ID = "call-report-cell"
CELL_ID = "net-sales-3"
CASES = ("filtered-json", "filtered-memory", "unfiltered-json", "split-turn-json", "request-only-json")


def fixture(name):
    return json.loads((ROOT / "experiments" / "006-claim-check" / name).read_bytes())


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def build_agents(case, store, evidence, effects, *, initial_ticket=None):
    @function_tool(failure_error_function=None)
    def read_report(cell_id: str) -> str:
        """Read one cell of Apple's reported net sales."""
        effects.append("read_report")
        cell = next(row for row in evidence["cells"] if row["id"] == cell_id)
        return json.dumps(cell)

    @function_tool(needs_approval=True, failure_error_function=None)
    def publish_reviewed_report(ticket_digest: str) -> str:
        """Verify and publish the reviewed candidate identified by its ticket digest."""
        effects.append("publish_reviewed_report")
        ticket = store.pending(TASK)
        require(ticket is not None and ticket["digest"] == ticket_digest, "Approved ticket is no longer pending")
        verdict = verify(evidence, ticket["candidate"], ticket["target"])
        require(verdict["status"] == "verified", f"Evidence check failed: {verdict}")
        require(store.decide(ticket, "accept") == "published", "Expected a new publication")
        return "Published the verified annual report."

    reader_steps = []
    reviewer_steps = []
    if initial_ticket is not None:
        read = function_call("read_report", {"cell_id": CELL_ID}, call_id=READ_ID)
        route = function_call("transfer_to_reviewer", {}, call_id="call-handoff")
        reader_steps = [[read], [route]] if case == "split-turn-json" else [[read, route]]
        publish_args = {"ticket_digest": initial_ticket["digest"]}
        reviewer_steps.append([function_call("publish_reviewed_report", publish_args, call_id="call-publish")])
    reviewer_steps.append([assistant_message("Review complete")])
    reviewer_model = ScriptedModel(reviewer_steps)
    reviewer = Agent(name="Reviewer", model=reviewer_model, tools=[publish_reviewed_report])
    filter_handoff = case in ("filtered-json", "filtered-memory", "split-turn-json")
    reader = Agent(
        name="Reader",
        model=ScriptedModel(reader_steps),
        tools=[read_report],
        handoffs=[handoff(reviewer, input_filter=remove_all_tools if filter_handoff else None)],
    )
    request_filter = make_reviewer_filter(reviewer, "read_report") if case == "request-only-json" else None
    return reader, reviewer_model, RunConfig(tracing_disabled=True, call_model_input_filter=request_filter)


def visible_read_items(model):
    """Count the observed call and its output separately in each reviewer request."""
    return [[item["type"] for item in request.input if item.get("call_id") == READ_ID]
            for request in model.calls]


def saved_read_output(snapshot, evidence):
    """Read the paired tool result from generated run items, excluding user input."""
    items = [item["raw_item"] for item in snapshot.get("generated_items", [])]
    read_calls = [item for item in items if item.get("call_id") == READ_ID
                  and item.get("type") == "function_call" and item.get("name") == "read_report"]
    outputs = [item for item in items if item.get("call_id") == READ_ID
               and item.get("type") == "function_call_output"]
    require(len(read_calls) == len(outputs) == 1, "Checkpoint needs one read_report call and its matching output")
    try:
        arguments = json.loads(read_calls[0]["arguments"])
        saved_cell = json.loads(outputs[0]["output"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AssertionError("Checkpoint read_report arguments or result are missing or invalid JSON") from exc
    require(arguments == {"cell_id": CELL_ID}, "Checkpoint read_report call requested the wrong cell")
    cell = next(row for row in evidence["cells"] if row["id"] == CELL_ID)
    require(saved_cell == cell, f"Checkpoint read_report output differs from source cell {CELL_ID}")
    return saved_cell


async def run_phase(case, directory, phase):
    store = ReviewStore(directory / "reviews.sqlite")
    checkpoint = directory / "paused.json"
    evidence = fixture("apple.json")
    effects = []
    error = None
    saved_cell = None
    if phase == "resume":
        reader, reviewer_model, config = build_agents(case, store, evidence, effects)
        snapshot = json.loads(checkpoint.read_bytes())
        if case == "request-only-json":
            saved_cell = saved_read_output(snapshot, evidence)
        try:
            state = await RunState.from_json(reader, snapshot)
        except UserError as exc:
            if case != "filtered-json" or str(exc) != RESTORE_ERROR:
                raise
            error = str(exc)
    else:
        store.start(TASK, fixture("annual-question.json"))
        ticket = store.submit(TASK, 0, fixture("correct-year.json"))
        reader, reviewer_model, config = build_agents(case, store, evidence, effects, initial_ticket=ticket)
        paused = await Runner.run(reader, json.dumps(ticket), run_config=config)
        state = paused.to_state()
        require([i.tool_name for i in state.get_interruptions()] == ["publish_reviewed_report"],
                "Expected publication approval")
        require(effects == ["read_report"] and store.pending(TASK) == ticket, "Unexpected pre-approval side effect")
        if phase == "pause":
            checkpoint.write_text(json.dumps(state.to_json()), encoding="utf-8")

    if phase != "pause" and error is None:
        require(case != "filtered-json", "Pinned SDK unexpectedly restored the filtered same-turn checkpoint")
        approvals = state.get_interruptions()
        require([i.tool_name for i in approvals] == ["publish_reviewed_report"], "Lost the pending approval")
        state.approve(approvals[0])
        finished = await Runner.run(reader, state, run_config=config)
        require(finished.final_output == "Review complete", "Unexpected final model response")
    return effects, visible_read_items(reviewer_model), error, saved_cell


def invoke_phase(case, directory, phase):
    return asyncio.run(run_phase(case, directory, phase))


def isolated_phase(case, directory, phase):
    # Each worker exits before any subsequent phase gets access to the checkpoint.
    with get_context("spawn").Pool(1) as worker:
        result = worker.apply_async(invoke_phase, (case, directory, phase)).get(timeout=90)
        worker.close()
        worker.join()
    return result


def replay(case, directory):
    if case == "filtered-memory":
        effects, history, error, saved_cell = invoke_phase(case, directory, "memory")
    else:
        effects, history, _, _ = isolated_phase(case, directory, "pause")
        new_effects, new_history, error, saved_cell = isolated_phase(case, directory, "resume")
        effects.extend(new_effects)
        history.extend(new_history)
    expected_visible = ["function_call", "function_call_output"] if case == "unfiltered-json" else []
    require(history == [expected_visible] * (1 if error else 2), f"{case}: unexpected reviewer inputs {history}")
    result = ReviewStore(directory / "reviews.sqlite").result(TASK)
    if error:
        require(effects == ["read_report"] and result["status"] == "awaiting_review", "Failed restore altered the draft")
    else:
        require(effects == ["read_report", "publish_reviewed_report"], f"{case}: unexpected tool executions {effects}")
        require(result["status"] == "published" and result["published"] == fixture("correct-year.json"),
                "Published candidate differs")
    report = {"case": case, "restore_error": error, "tool_executions": effects,
              "reader_items_in_reviewer_requests": history, "review": result}
    if saved_cell is not None:
        report["checkpoint_read_output"] = saved_cell
    return report


def run_trials():
    installed = version("openai-agents")
    if installed != SDK_VERSION:
        raise RuntimeError(f"This comparison requires openai-agents=={SDK_VERSION}, found {installed}")
    results = []
    for case in CASES:
        with TemporaryDirectory() as tmp:
            results.append(replay(case, Path(tmp)))
    return {"openai_agents": installed, "cases": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Show reviewer inputs, tool counts and published claims")
    args = parser.parse_args()
    report = run_trials()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for row in report["cases"]:
            visible = [len(items) for items in row["reader_items_in_reviewer_requests"]]
            print(f"{row['case']:16} {row['review']['status']:16} tool executions={row['tool_executions']}, "
                  f"reader items per reviewer request={visible}")
