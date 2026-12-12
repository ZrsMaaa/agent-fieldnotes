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
    extract_cells,
    replay_cells,
    requested_year,
    run_case,
)


def audit_case(mode, cells):
    """Compare the parent's results to the source, and each callback to its task's result."""
    final_answers = {}
    lock = Lock()

    def record(step, agent):
        call_id = f"lookup-{requested_year(agent.task)}"
        (cell,) = extract_cells(step.output)
        with lock:
            final_answers.setdefault(call_id, []).append(cell)

    receipts = run_case(mode, cells, on_worker_final=record)
    years = YEARS[:1] if mode == "single" else YEARS
    expected = {f"lookup-{year}": cells[year] for year in years}
    expected_callbacks = {call_id: [cell] for call_id, cell in receipts.items()}

    return {
        "receipts_match_requests": receipts == expected,
        "callbacks_match_receipts": final_answers == expected_callbacks,
        "parent_receipts": receipts,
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
