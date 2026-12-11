"""Enumerate delivery orders for two independent reviews and one revised draft."""

import argparse
from collections import Counter
from itertools import permutations
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from review_store import ReviewStore


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from claimcheck import verify


def load_fixture(name):
    return json.loads((ROOT / "experiments" / "006-claim-check" / name).read_bytes())


def run_schedule(store, case, order, fixtures):
    evidence, annual, quarter, annual_target = fixtures
    quarter_target = {**annual_target, "period": "Q4"}
    first, second = (annual, quarter) if case == "latest_wrong" else (quarter, annual)
    store.start("A", annual_target)
    store.start("B", quarter_target)
    tickets = {
        "A1": store.submit("A", 0, first),
        "A2": store.submit("A", 1, second),
        "B1": store.submit("B", 0, quarter),
    }
    # All reviews are made against the submitted snapshot before the network reorders them.
    decisions = {}
    for name, ticket in tickets.items():
        verdict = verify(evidence, ticket["candidate"], ticket["target"])
        decisions[name] = "accept" if verdict["status"] == "verified" else "revise"
    if decisions["A1"] == decisions["A2"] or decisions["B1"] != "accept":
        raise AssertionError(f"Unexpected reviewer decisions: {decisions}")

    latest = {"A": second, "B": quarter}
    expected = {"A": None if case == "latest_wrong" else annual, "B": quarter}
    seen_tasks = set()
    baseline = {"A": None, "B": None}
    committed = Counter()
    actions = []
    for message in order:
        ticket = tickets[message]
        task = ticket["task_id"]
        decision = decisions[message]

        # Synthetic asynchronous baseline: first reply per task settles the current draft.
        if task not in seen_tasks:
            seen_tasks.add(task)
            if decision == "accept":
                baseline[task] = latest[task]
        action = store.decide(ticket, decision)
        if action == "published":
            committed[task] += 1
        actions.append(action)

    bound = {task: store.result(task)["published"] for task in latest}
    expected_commits = Counter({task: 1 for task, claim in expected.items() if claim is not None})
    if bound != expected or committed != expected_commits:
        raise AssertionError(f"{case} {order}: {actions}, {bound}, {committed}, expected {expected}")

    return {
        "case": case,
        "order": list(order),
        "review_decisions": decisions,
        "store_replies": actions,
        "expected_cells": cell_ids(expected),
        "bound_cells": cell_ids(bound),
        "unbound_cells": cell_ids(baseline),
        "unsafe_publication": any(claim is not None and claim != expected[t] for t, claim in baseline.items()),
        "missed_correct_publication": any(baseline[t] is None and claim is not None for t, claim in expected.items()),
    }


def cell_ids(claims):
    return {task: claim["citation"]["cell_id"] if claim else None for task, claim in claims.items()}


def replay():
    fixtures = tuple(load_fixture(name) for name in (
        "apple.json", "correct-year.json", "quarter-answer.json", "annual-question.json"))
    # B1 is a redelivery of the same ticket, so the two copies are indistinguishable.
    orders = sorted(set(permutations(("A1", "A2", "B1", "B1"))))
    runs = []
    with TemporaryDirectory() as directory:
        for case in ("latest_wrong", "latest_correct"):
            for i, order in enumerate(orders):
                path = Path(directory) / f"{case}-{i}.sqlite"
                runs.append(run_schedule(ReviewStore(path), case, order, fixtures))
    wrong = sum(run["unsafe_publication"] for run in runs)
    lost = sum(run["missed_correct_publication"] for run in runs)
    if (len(runs), wrong, lost) != (24, 6, 6):
        raise AssertionError(f"Unexpected control counts: {len(runs)}, {wrong}, {lost}")
    return {"schedules": len(runs), "unbound_unsafe": wrong, "unbound_missed": lost,
            "bound_matching_schedules": len(runs), "runs": runs}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Include the ordered events and publication cells")
    args = parser.parse_args()
    report = replay()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for key in ("schedules", "unbound_unsafe", "unbound_missed", "bound_matching_schedules"):
            print(f"{key}: {report[key]}")
