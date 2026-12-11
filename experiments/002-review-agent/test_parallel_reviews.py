from functools import partial
from importlib.util import find_spec
import multiprocessing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
import unittest
from unittest.mock import patch


def deliver_concurrently(database, thread_id, reply, ready):
    from parallel_reviews import submit_decisions

    ready.wait(timeout=60)
    submit_decisions(database, thread_id, [reply])


def exit_during_start(database, thread_id, saved_count):
    import parallel_reviews
    from langgraph.checkpoint.sqlite import SqliteSaver

    if saved_count == 0:
        with patch.object(parallel_reviews, "interrupt", lambda _: os._exit(73)):
            parallel_reviews.start_reviews(database, thread_id)
        return

    put_writes = SqliteSaver.put_writes
    lock = Lock()

    def exit_after_first_interrupt(saver, config, writes, *args, **kwargs):
        # Hold the other writer until the process exits with exactly one saved question.
        with lock:
            result = put_writes(saver, config, writes, *args, **kwargs)
            if any(channel == "__interrupt__" for channel, _ in writes):
                os._exit(73)
            return result

    with patch.object(SqliteSaver, "put_writes", exit_after_first_interrupt):
        parallel_reviews.start_reviews(database, thread_id)


def exit_during_submission(database, thread_id, replies, receipt_count):
    import parallel_reviews
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.graph.state import CompiledStateGraph

    if receipt_count != 1:
        invoke = CompiledStateGraph.invoke

        def exit_at_invoke(graph, *args, **kwargs):
            if receipt_count == len(replies):
                invoke(graph, *args, **kwargs)
            os._exit(73)

        with patch.object(CompiledStateGraph, "invoke", exit_at_invoke):
            parallel_reviews.submit_decisions(database, thread_id, replies)
        return

    interrupt = parallel_reviews.interrupt
    put_writes = SqliteSaver.put_writes

    def hold_quarterly_draft(request):
        # Keep the whole step from finishing before the annual receipt reaches disk.
        if request["draft"] == "draft_b":
            Event().wait(timeout=30)
            raise TimeoutError("Annual receipt was never written")
        return interrupt(request)

    def exit_after_outcome(saver, config, writes, *args, **kwargs):
        result = put_writes(saver, config, writes, *args, **kwargs)
        if any(channel == "outcomes" for channel, _ in writes):
            os._exit(73)
        return result

    with (
        patch.object(parallel_reviews, "interrupt", hold_quarterly_draft),
        patch.object(SqliteSaver, "put_writes", exit_after_outcome),
    ):
        parallel_reviews.submit_decisions(database, thread_id, replies)


@unittest.skipUnless(
    all(find_spec(name) for name in (
        "langgraph", "langgraph.graph", "langgraph.checkpoint", "langgraph.checkpoint.sqlite",
    )),
    "requires LangGraph and its SQLite checkpointer",
)
class ParallelReviewTests(unittest.TestCase):
    def setUp(self):
        from parallel_reviews import read_reviews, reference_reply, start_reviews, submit_decisions

        self.database = Path(self.enterContext(TemporaryDirectory())) / "reviews.db"
        self.thread_id = "annual-reviews"
        self.read = partial(read_reviews, self.database, self.thread_id)
        self.submit = partial(submit_decisions, self.database, self.thread_id)
        self.initial = start_reviews(self.database, self.thread_id)
        self.replies = [reference_reply(request) for request in self.initial["pending"]]

    def run_until_exit(self, target, *args):
        process = multiprocessing.get_context("spawn").Process(target=target, args=(self.database, *args))
        process.start()
        try:
            process.join(timeout=90)
            self.assertEqual(process.exitcode, 73)
        finally:
            if process.is_alive():
                process.terminate()
                process.join()
            process.close()

    def test_restart_after_exit_while_opening_parallel_requests(self):
        from parallel_reviews import read_reviews, reference_reply, start_reviews, submit_decisions

        for saved_count in (0, 1):
            with self.subTest(saved_count=saved_count):
                thread = f"crashed-after-{saved_count}"
                self.run_until_exit(exit_during_start, thread, saved_count)
                before = read_reviews(self.database, thread)
                self.assertEqual(len(before["pending"]), saved_count)
                self.assertEqual(before["outcomes"], [])
                recovered = start_reviews(self.database, thread)
                self.assertCountEqual([r["draft"] for r in recovered["pending"]], ["draft_a", "draft_b"])
                for request in before["pending"]:
                    self.assertIn(request, recovered["pending"])
                replies = [reference_reply(r) for r in recovered["pending"]]
                final = submit_decisions(self.database, thread, replies)
                self.assertCountEqual(final["outcomes"], replies)
                self.assertEqual(final["pending"], [])

    def test_restart_finishes_accepted_batch_without_redelivery(self):
        from parallel_reviews import read_reviews, reference_reply, start_reviews, submit_decisions

        for count in (0, 1, 2):
            with self.subTest(persisted_receipts=count):
                thread = f"submit-exit-{count}"
                pending = start_reviews(self.database, thread)["pending"]
                replies = [reference_reply(item) for item in reversed(pending)]
                self.run_until_exit(exit_during_submission, thread, replies, count)
                before = read_reviews(self.database, thread)
                self.assertEqual(len(before["outcomes"]), count)
                self.assertEqual(len(before["pending"]), 2 - count)
                self.assertEqual(start_reviews(self.database, self.thread_id), self.initial)
                final = start_reviews(self.database, thread)
                self.assertCountEqual(final["outcomes"], replies)
                self.assertEqual(final["pending"], [])
                self.assertEqual(start_reviews(self.database, thread), final)
                self.assertEqual(submit_decisions(self.database, thread, replies), final)

    def test_conflict_cannot_replace_an_accepted_reply_before_its_receipt(self):
        from parallel_reviews import start_reviews

        first, second = self.replies
        self.run_until_exit(exit_during_submission, self.thread_id, [first], 0)
        with self.assertRaises(ValueError):
            self.submit([second, {**first, "decision": second["decision"]}])
        self.assertEqual(self.read(), self.initial)
        recovered = start_reviews(self.database, self.thread_id)
        self.assertEqual(recovered["outcomes"], [first])
        self.assertEqual([p["id"] for p in recovered["pending"]], [second["id"]])

    def test_delivering_a_sibling_recovers_the_first_accepted_reply(self):
        first, second = self.replies
        self.run_until_exit(exit_during_submission, self.thread_id, [first], 0)
        final = self.submit([second])
        self.assertCountEqual(final["outcomes"], self.replies)
        self.assertEqual(final["pending"], [])

    def test_reverse_arrival_matches_both_interrupted_drafts(self):
        self.assertEqual(len({reply["id"] for reply in self.replies}), 2)
        self.assertCountEqual(
            [(reply["draft"], reply["decision"]) for reply in self.replies],
            [("draft_a", "publish"), ("draft_b", "revise")],
        )
        self.submit(self.replies[::-1])
        completed = self.read()
        self.assertEqual(completed["pending"], [])
        self.assertCountEqual(completed["outcomes"], self.replies)

    def test_retry_after_partial_and_complete_delivery(self):
        first, second = self.replies
        partial_review = self.submit([first, first])
        self.assertEqual(partial_review["outcomes"], [first])
        self.assertEqual([p["id"] for p in partial_review["pending"]], [second["id"]])
        self.assertEqual(self.submit([first]), partial_review)
        self.submit([first, second])
        completed = self.read()
        self.assertCountEqual(completed["outcomes"], self.replies)
        self.assertEqual(completed["pending"], [])
        self.assertEqual(self.submit([second, first]), completed)
        with self.assertRaises(ValueError):
            self.submit([{**first, "decision": second["decision"]}])
        self.assertEqual(self.read(), completed)

    def test_invalid_batch_leaves_all_pending_decisions_untouched(self):
        from parallel_reviews import start_reviews

        first, second = self.replies
        invalid = [
            {**second, "id": "0" * 32},
            {**second, "draft": first["draft"]},
            {**second, "decision": "perhaps"},
            {**first, "decision": second["decision"]},
        ]
        for reply in invalid:
            with self.subTest(reply=reply):
                with self.assertRaises(ValueError):
                    self.submit([first, reply])
                self.assertEqual(self.read(), self.initial)
                self.assertEqual(start_reviews(self.database, self.thread_id), self.initial)

    def test_conflicting_retry_preserves_the_record_and_its_pending_sibling(self):
        first, second = self.replies
        after_first = self.submit([first])
        with self.assertRaises(ValueError):
            self.submit([second, {**first, "decision": second["decision"]}])
        self.assertEqual(self.read(), after_first)

    def test_two_processes_can_deliver_independent_approvals(self):
        context = multiprocessing.get_context("spawn")
        ready = context.Barrier(2)
        workers = [
            context.Process(target=deliver_concurrently, args=(self.database, self.thread_id, reply, ready))
            for reply in self.replies
        ]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=90)
                self.assertEqual(worker.exitcode, 0, "Approval worker failed or timed out")
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
                worker.close()
        completed = self.read()
        self.assertCountEqual(completed["outcomes"], self.replies)
        self.assertEqual(completed["pending"], [])
