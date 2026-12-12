"""Check delegated lookup results and the final answers delivered to worker callbacks."""

import argparse
import json
from pathlib import Path
from threading import Lock

from smolagents import __version__

from replay import (
    MODES,
    SOURCE,
    YEARS,
    collect_case,
    extract_cells,
    replay_cells,
    requested_year,
)


def audit_case(mode, cells):
    """Compare the parent's results to the source, and each callback to its task's result."""
    final_answers = {}
    lock = Lock()

    def record(step, agent):
        call_id = f"lookup-{requested_year(agent.task)}"
        reported_cells = []
        if isinstance(step.output, str):
            try:
                reported_cells = extract_cells(step.output)
            except json.JSONDecodeError:
                pass
        cell = reported_cells[0] if len(reported_cells) == 1 else None
        with lock:
            final_answers.setdefault(call_id, []).append(cell)

    receipts, model_input = collect_case(mode, cells, on_worker_final=record)
    years = YEARS[:1] if mode == "single" else YEARS
    expected = {f"lookup-{year}": cells[year] for year in years}
    expected_callbacks = {call_id: [cell] for call_id, cell in (receipts or {}).items()}

    return {
        "receipts_match_requests": receipts == model_input == expected,
        "callbacks_match_receipts": (
            expected_callbacks.keys() == expected.keys()
            and final_answers == expected_callbacks
        ),
        "parent_receipts": receipts,
        "parent_model_input": model_input,
        "worker_final_answers": final_answers,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = ("single", *MODES)
    parser.add_argument("--mode", choices=modes, action="append")
    parser.add_argument("--source", type=Path, default=SOURCE)
    args = parser.parse_args(argv)
    cells = replay_cells(args.source)
    results = {
        mode: audit_case(mode, cells) for mode in dict.fromkeys(args.mode or modes)
    }
    print(json.dumps({"smolagents": __version__, "modes": results}, indent=2))
    passed = all(
        row["receipts_match_requests"] and row["callbacks_match_receipts"]
        for row in results.values()
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
