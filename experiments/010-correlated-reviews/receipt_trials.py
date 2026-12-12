"""Replay each order of four deliveries, uninterrupted and at every restart boundary."""

import asyncio
from itertools import permutations
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from review_join import replay, review_draft


async def compare_redeliveries(directory: Path) -> list[dict]:
    task = "apple-annual-sales"
    amount, period = review_draft(task, 1, "wrong-period.json")
    replies = {
        "amount": amount,
        "period_fail": period,
        "period_pass": period.model_copy(update={"passed": True}),
    }
    cases = [
        ("identical_retry", "period_fail", [False], "revise"),
        ("contradictory_retry", "period_pass", [False, True], "conflict"),
    ]
    results = []
    for case, retry, expected_period, expected_status in cases:
        orders = sorted(set(permutations(("amount", "amount", "period_fail", retry))))
        expected = [{
            "task_id": task, "revision": 1, "digest": amount.digest, "amount": [True],
            "period": expected_period, "status": expected_status,
        }]
        multiple_decisions = 0
        any_publish = 0
        conflicting_decisions = 0
        checked = 0
        for order in orders:
            events = [replies[label] for label in order]
            for boundary in (None, *range(len(events) + 1)):
                control = await replay(events, restart_at=boundary)
                decisions = {row["decision"] for row in control}
                multiple_decisions += len(control) > 1
                any_publish += "publish" in decisions
                conflicting_decisions += decisions == {"publish", "revise"}
                rows = await replay(
                    events, restart_at=boundary, receipt_db=directory / f"{case}-{checked}.sqlite"
                )
                if rows != expected:
                    raise AssertionError(f"{case}, order={order}, restart_at={boundary}: {rows!r}")
                checked += 1
        results.append({
            "case": case,
            "distinct_orders": len(orders),
            "schedules": checked,
            "control_multiple_decisions": multiple_decisions,
            "control_any_publish": any_publish,
            "control_conflicting_decisions": conflicting_decisions,
            "durable_status": expected_status,
            "durable_verified": checked,
        })
    return results


if __name__ == "__main__":
    with TemporaryDirectory() as temp:
        print(json.dumps(asyncio.run(compare_redeliveries(Path(temp))), indent=2))
