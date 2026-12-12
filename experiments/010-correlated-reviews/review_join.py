"""Pair amount and period reviews for successive drafts in LlamaIndex Workflows."""

import argparse
import asyncio
from collections.abc import Sequence
import hashlib
from itertools import permutations
import json
from pathlib import Path
import sys

from pydantic import Field
from workflows import Context, Workflow, step
from workflows.events import Event, StartEvent, StopEvent

from receipt_store import ReviewReceipts

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from claimcheck import verify


FIXTURES = Path(__file__).resolve().parents[1] / "006-claim-check"


class Review(Event):
    task_id: str
    revision: int
    passed: bool
    digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class AmountReview(Review):
    pass


class PeriodReview(Review):
    pass


class Boundary(Event):
    finish: bool = False


class BeginReviews(StartEvent):
    initial: list[AmountReview | PeriodReview]


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_bytes())


def review_digest(candidate: dict, target: dict, evidence: dict) -> str:
    """Identify what the reviewers saw, including the source snapshot."""
    inputs = {"candidate": candidate, "target": target, "evidence": evidence}
    canonical = json.dumps(inputs, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def review_claim(
    task_id: str, revision: int, candidate: dict, target: dict, evidence: dict
) -> tuple[AmountReview, PeriodReview]:
    if not isinstance(target, dict):
        raise ValueError("Review requires a target question object")
    verdict = verify(evidence, candidate, target)
    resolved = verdict["evidence"] is not None
    mismatches = verdict["mismatches"]
    address = {"task_id": task_id, "revision": revision,
               "digest": review_digest(candidate, target, evidence)}
    return (
        AmountReview(**address, passed=resolved and "amount" not in mismatches),
        PeriodReview(**address, passed=resolved and set(mismatches).issubset({"amount"})),
    )


def review_draft(task_id: str, revision: int, claim_file: str) -> tuple[AmountReview, PeriodReview]:
    return review_claim(task_id, revision, fixture(claim_file),
                        fixture("annual-question.json"), fixture("apple.json"))


class ReviewWorkflow(Workflow):
    def __init__(self, *, shared_buffer: bool = False, receipt_db: str | Path | None = None):
        if shared_buffer and receipt_db is not None:
            raise ValueError("shared_buffer and receipt_db cannot be used together")
        # A timed-out asyncio.to_thread write can still commit when the SQLite lock clears.
        super().__init__(timeout=10 if receipt_db is None else None)
        self.shared_buffer = shared_buffer
        self._receipt_db = receipt_db
        self._receipts: ReviewReceipts | None = None

    @step
    async def start(self, ctx: Context, ev: BeginReviews) -> AmountReview | PeriodReview | Boundary | None:
        for review in ev.initial:
            ctx.send_event(review)
        # A returned event can overtake reviews queued with send_event.
        ctx.send_event(Boundary())

    @step(num_workers=1)
    async def collect(self, ctx: Context, ev: AmountReview | PeriodReview | Boundary) -> StopEvent | None:
        if self._receipt_db is not None and self._receipts is None:
            self._receipts = await asyncio.to_thread(ReviewReceipts, self._receipt_db)

        if isinstance(ev, Boundary):
            if ev.finish:
                if self._receipts is not None:
                    return StopEvent(result=await asyncio.to_thread(self._receipts.status))
                return StopEvent(result=await ctx.store.get("decisions", default=[]))
            ctx.write_event_to_stream(ev)
            return None

        if self._receipts is not None:
            role = "amount" if isinstance(ev, AmountReview) else "period"
            await asyncio.to_thread(
                self._receipts.record, ev.task_id, ev.revision, role, ev.passed, digest=ev.digest
            )
            return None

        address = [ev.task_id, ev.revision]
        if ev.digest is not None:
            address.append(ev.digest)
        buffer_id = "shared" if self.shared_buffer else json.dumps(address)
        pair = ctx.collect_events(ev, [AmountReview, PeriodReview], buffer_id=buffer_id)
        if pair:
            amount, period = pair
            decisions = await ctx.store.get("decisions", default=[])
            decision = {
                "amount_review": [amount.task_id, amount.revision],
                "period_review": [period.task_id, period.revision],
                "decision": "publish" if amount.passed and period.passed else "revise",
            }
            if amount.digest is not None or period.digest is not None:
                decision.update(amount_digest=amount.digest, period_digest=period.digest)
            decisions.append(decision)
            await ctx.store.set("decisions", decisions)
        return None


async def replay(
    reviews: Sequence[AmountReview | PeriodReview],
    *,
    shared_buffer: bool = False,
    restart_at: int | None = None,
    receipt_db: str | Path | None = None,
) -> list[dict]:
    if restart_at is not None and not 0 <= restart_at <= len(reviews):
        raise ValueError("restart_at must be a boundary in the input sequence")
    workflow = ReviewWorkflow(shared_buffer=shared_buffer, receipt_db=receipt_db)
    prefix = len(reviews) if restart_at is None else restart_at
    handler = workflow.run(start_event=BeginReviews(initial=list(reviews[:prefix])))
    async for event in handler.stream_events():
        if isinstance(event, Boundary):
            break

    if restart_at is not None:
        snapshot = json.loads(json.dumps(handler.ctx.to_dict()))
        await handler.cancel_run()
        workflow = ReviewWorkflow(shared_buffer=shared_buffer, receipt_db=receipt_db)
        handler = workflow.run(ctx=Context.from_dict(workflow, snapshot))

    for review in reviews[prefix:]:
        handler.ctx.send_event(review)
    handler.ctx.send_event(Boundary(finish=True))
    return await handler


async def compare_orders(reviews):
    expected = {(review.task_id, review.revision, review.digest): "publish" for review in reviews}
    for review in reviews:
        if not review.passed:
            expected[review.task_id, review.revision, review.digest] = "revise"

    matrix = []
    for shared in (True, False):
        for restart_at in (None, 2):
            counts = {"correct": 0, "incomplete": 0, "mixed": 0, "wrong_decision": 0}
            for order in permutations(reviews):
                rows = await replay(order, shared_buffer=shared, restart_at=restart_at)
                if len(rows) != len(expected):
                    counts["incomplete"] += 1
                elif any(
                    row["amount_review"] != row["period_review"]
                    or row.get("amount_digest") != row.get("period_digest")
                    for row in rows
                ):
                    counts["mixed"] += 1
                elif {
                    (*row["amount_review"], row.get("amount_digest")): row["decision"]
                    for row in rows
                } != expected:
                    counts["wrong_decision"] += 1
                else:
                    counts["correct"] += 1
            matrix.append({"shared_buffer": shared, "restart_at": restart_at, **counts})
    return matrix


async def main(matrix: bool):
    amount1, period1 = review_draft("apple-annual-sales", 1, "wrong-period.json")
    amount2, period2 = review_draft("apple-annual-sales", 2, "correct-year.json")
    reviews = [amount1, period2, amount2, period1]
    if matrix:
        output = await compare_orders(reviews)
    else:
        output = {
            "shared_buffer": await replay(reviews, shared_buffer=True),
            "per_draft": await replay(reviews),
            "per_draft_restored_after_two": await replay(reviews, restart_at=2),
        }
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", action="store_true", help="compare all 24 arrival orders")
    asyncio.run(main(parser.parse_args().matrix))
