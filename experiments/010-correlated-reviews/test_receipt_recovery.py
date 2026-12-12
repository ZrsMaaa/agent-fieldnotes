import asyncio
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from workflows import Context

from review_join import BeginReviews, Boundary, ReviewWorkflow, replay, review_draft


TASK = "apple-annual-sales"


async def _exit_after_first_receipt(database: Path, checkpoint: Path) -> None:
    workflow = ReviewWorkflow(receipt_db=database)
    handler = workflow.run(start_event=BeginReviews(initial=[]))
    stream = handler.stream_events()
    async for marker in stream:
        if isinstance(marker, Boundary):
            break
    checkpoint.write_text(json.dumps(handler.ctx.to_dict()), encoding="utf-8")
    amount, _ = review_draft(TASK, 1, "wrong-period.json")
    handler.ctx.send_event(amount)
    handler.ctx.send_event(Boundary())
    async for marker in stream:
        if isinstance(marker, Boundary):
            os._exit(23)  # The receipt is committed. The saved workflow context is older.
    raise AssertionError("The collector did not process the amount review")


def _send_from_process(database: Path, start, amount_worker: bool) -> None:
    amount, period = review_draft(TASK, 1, "wrong-period.json")
    next_amount, next_period = review_draft(TASK, 2, "correct-year.json")
    if amount_worker:
        partial_amount, _ = review_draft("unanswered", 1, "correct-year.json")
        reviews = [amount, next_amount, period, partial_amount]
    else:
        reviews = [period.model_copy(update={"passed": True}), amount, next_period]
    start.wait(timeout=30)
    asyncio.run(replay(reviews, receipt_db=database))


class ReceiptRecoveryTests(unittest.TestCase):
    def test_restore_old_context_after_worker_exits_without_resending_amount(self):
        with TemporaryDirectory() as temp:
            database = Path(temp) / "receipts.sqlite"
            checkpoint = Path(temp) / "before-amount.json"
            child = subprocess.run(
                [sys.executable, "-c",
                 "import asyncio, sys; from pathlib import Path; "
                 "from test_receipt_recovery import _exit_after_first_receipt; "
                 "asyncio.run(_exit_after_first_receipt(*map(Path, sys.argv[1:])))",
                 str(database), str(checkpoint)],
                cwd=Path(__file__).resolve().parent, capture_output=True, text=True, timeout=40,
            )
            self.assertEqual(child.returncode, 23, child.stderr)
            _, period = review_draft(TASK, 1, "wrong-period.json")

            async def restore():
                workflow = ReviewWorkflow(receipt_db=database)
                context = Context.from_dict(workflow, json.loads(checkpoint.read_text(encoding="utf-8")))
                handler = workflow.run(ctx=context)
                handler.ctx.send_event(period)
                handler.ctx.send_event(Boundary(finish=True))
                return await handler

            expected = [{"task_id": TASK, "revision": 1, "digest": period.digest, "amount": [True],
                         "period": [False], "status": "revise"}]
            self.assertEqual(asyncio.run(restore()), expected)
            self.assertEqual(asyncio.run(restore()), expected)

    def test_two_processes_keep_contradiction_separate_from_other_drafts(self):
        from receipt_store import ReviewReceipts

        with TemporaryDirectory() as temp:
            database = Path(temp) / "receipts.sqlite"
            context = multiprocessing.get_context("spawn")
            start = context.Barrier(2)
            workers = [context.Process(target=_send_from_process, args=(database, start, side))
                       for side in (True, False)]
            try:
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join(timeout=40)
                self.assertEqual([worker.exitcode for worker in workers], [0, 0])
            finally:
                for worker in workers:
                    if worker.pid is not None and worker.is_alive():
                        worker.kill()
                        worker.join()
                    worker.close()

            first, _ = review_draft(TASK, 1, "wrong-period.json")
            second, _ = review_draft(TASK, 2, "correct-year.json")
            self.assertEqual(ReviewReceipts(database).status(), [
                {"task_id": TASK, "revision": 1, "digest": first.digest, "amount": [True],
                 "period": [False, True], "status": "conflict"},
                {"task_id": TASK, "revision": 2, "digest": second.digest, "amount": [True],
                 "period": [True], "status": "publish"},
                {"task_id": "unanswered", "revision": 1, "digest": second.digest, "amount": [True],
                 "period": [], "status": "pending"},
            ])
