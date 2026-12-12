"""Replay replies from independent producers that assigned the same task and revision."""

import asyncio
from itertools import permutations
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from review_join import fixture, replay, review_claim, review_digest
from receipt_store import ReviewReceipts

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "002-review-agent"))
from review_store import ReviewStore


TASK = "apple-annual-sales"


def review_ticket(ticket: dict, evidence: dict):
    return review_claim(
        ticket["task_id"], ticket["revision"], ticket["candidate"], ticket["target"], evidence
    )


def apply_receipts(store: ReviewStore, ticket: dict, evidence: dict, database: Path) -> str:
    """Read a closed batch from the receipt store before deciding the original ticket."""
    digest = review_digest(ticket["candidate"], ticket["target"], evidence)
    rows = ReviewReceipts(database, create=False).status()
    matching = [
        row for row in rows
        if row["task_id"] == ticket["task_id"] and row["revision"] == ticket["revision"]
        and row.get("digest") == digest
    ]
    if not matching:
        return "pending"
    (row,) = matching
    if row["status"] in ("pending", "conflict"):
        return row["status"]
    decision = {"publish": "accept", "revise": "revise"}[row["status"]]
    return store.decide(ticket, decision)


def issue_tickets(directory: Path):
    target = fixture("annual-question.json")
    quarterly = fixture("wrong-period.json")
    annual = fixture("correct-year.json")
    wrong_amount = {**annual, "amount": quarterly["amount"]}
    issued = {}
    for name, candidate in (("wrong_period", quarterly), ("wrong_amount", wrong_amount), ("correct", annual)):
        store = ReviewStore(directory / f"{name}.sqlite")
        store.start(TASK, target)
        issued[name] = store, store.submit(TASK, 0, candidate)
    return issued


async def run_trial(directory: Path) -> dict:
    issued = issue_tickets(directory)
    evidence = fixture("apple.json")
    votes = {name: review_ticket(ticket, evidence) for name, (_, ticket) in issued.items()}
    amount_a, period_a = votes["wrong_period"]
    amount_b, period_b = votes["wrong_amount"]

    # Replay the same replies without content IDs to measure the old grouping.
    crossed = [amount_a, period_b]
    control = [event.model_copy(update={"digest": None}) for event in crossed]
    unbound = await replay(control, restart_at=1, receipt_db=directory / "control.sqlite")
    database = directory / "receipts.sqlite"
    pending = await replay(crossed, restart_at=1, receipt_db=database)
    completed = await replay([period_a, amount_b, *votes["correct"]], receipt_db=database)
    effects = {
        name: apply_receipts(store, ticket, evidence, database)
        for name, (store, ticket) in issued.items()
    }

    checked = 0
    for order in permutations((amount_a, period_a, amount_b, period_b)):
        for boundary in (None, 2):
            path = directory / f"order-{checked}.sqlite"
            rows = await replay(order, restart_at=boundary, receipt_db=path)
            outcomes = {row["digest"]: row["status"] for row in rows}
            if outcomes != {amount_a.digest: "revise", amount_b.digest: "revise"} or len(rows) != 2:
                raise AssertionError((order, boundary, rows))
            checked += 1
    return {
        "unbound": unbound, "after_crossed_passes": pending, "completed": completed,
        "producer_effects": effects, "both_revised": checked,
    }


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        print(json.dumps(asyncio.run(run_trial(Path(tmp))), indent=2))
