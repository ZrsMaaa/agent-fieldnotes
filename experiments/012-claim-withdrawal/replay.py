"""Compare workflow cancellation with the outcome of an in-flight expense posting."""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from dbos import DBOS
from llama_agents.dbos import DBOSRuntime
from workflows import Workflow, step
from workflows.errors import WorkflowCancelledByUser
from workflows.events import StartEvent, StopEvent, WorkflowCancelledEvent

from ledger import create_tables, decide, receipt, register
from local_postgres import database

CASES = (
    "ordinary",
    "cancel_only",
    "withdraw_first",
    "posting_commits",
    "posting_rolls_back",
    "already_posted",
)


@dataclass
class Pause:
    case: str
    ready: Future = field(default_factory=Future)
    release: Event = field(default_factory=Event)
    worker: Future | None = None

    def wait(self, db):
        self.ready.set_result(db.info.backend_pid)
        if not self.release.wait(20):
            raise TimeoutError(self.case)


def post(connect, key, items, pause):
    """A synchronous call already dispatched to a worker can outlive its await."""
    with connect() as db:
        if pause and pause.case in ("cancel_only", "withdraw_first"):
            pause.wait(db)
        # An outer transaction keeps the decision private until we choose to commit.
        rollback = pause is not None and pause.case == "posting_rolls_back"
        with db.transaction(force_rollback=rollback):
            result = decide(db, key, items, "posted")
            if pause and pause.case in ("posting_commits", "posting_rolls_back"):
                pause.wait(db)
                if rollback:
                    result = "rolled_back"
        if pause and pause.case == "already_posted":
            pause.wait(db)
        return result


class Expense(Workflow):
    def __init__(self, runtime, connect, pool):
        super().__init__(runtime=runtime, workflow_name="expense.submit", timeout=35)
        self.connect = connect
        self.pool = pool
        self.pauses = {}

    @step
    async def submit(self, ev: StartEvent) -> StopEvent:
        key = ev.get("claim")
        pause = self.pauses.pop(key, None)
        task = self.pool.submit(post, self.connect, key, ev.get("items"), pause)
        if pause:
            pause.worker = task

            # Propagate a failure that happens before the worker reaches its pause.
            def finished(future):
                if not pause.ready.done():
                    pause.ready.set_exception(
                        future.exception() or RuntimeError("Missing pause")
                    )

            task.add_done_callback(finished)
        return StopEvent(result=await asyncio.wrap_future(task))


async def outcome(awaitable):
    try:
        result = await awaitable
    except WorkflowCancelledByUser:
        return "cancelled"
    if isinstance(result, WorkflowCancelledEvent):
        return "cancelled"
    return result.result if isinstance(result, StopEvent) else result


def withdraw(connect, key, items, started):
    with connect() as db:
        started.set_result(db.info.backend_pid)
        return decide(db, key, items, "withdrawn")


async def wait_for_lock(reader, holder, waiter):
    async with asyncio.timeout(5):
        query = "SELECT %s = ANY(pg_blocking_pids(%s))"
        while not reader.execute(query, (holder, waiter)).fetchone()[0]:
            await asyncio.sleep(0.01)


async def trial(flow, runtime, reader, case, index):
    key = f"claim-{index}"
    # Give independent claims distinct ticket IDs. Two meals have the same value.
    items = {
        f"{ticket}-{index}": cents
        for ticket, cents in (
            ("rail", 1000),
            ("meal-a", 2000),
            ("meal-b", 2000),
            ("parking", 500),
        )
    }
    register(reader, key, items)
    pause = None if case == "ordinary" else Pause(case)
    if pause:
        flow.pauses[key] = pause
    handler = flow.run(run_id=key, claim=key, items=items)
    pending_withdrawal = None
    try:
        if pause:
            writer = await asyncio.wrap_future(pause.ready)
            await handler.cancel_run()
        result = await outcome(handler)
        stored = await outcome(runtime.get_external_adapter(key).get_result())
        if pause and pause.worker.done():
            raise RuntimeError(f"Worker left the pause before readback for {key}")
        at_return, _ = receipt(reader, key)
        if case not in ("ordinary", "cancel_only"):
            started = Future()
            pending_withdrawal = flow.pool.submit(
                withdraw, flow.connect, key, items, started
            )
            other = await asyncio.wrap_future(started)
            if case in ("posting_commits", "posting_rolls_back"):
                await wait_for_lock(reader, writer, other)
            else:
                await asyncio.wrap_future(pending_withdrawal)
    finally:
        if pause:
            pause.release.set()
    worker = await asyncio.wrap_future(pause.worker) if pause else result
    withdrawal = (
        await asyncio.wrap_future(pending_withdrawal) if pending_withdrawal else None
    )
    before_retry = receipt(reader, key)

    # Fresh workflow IDs, same claim ID. Altering two amounts preserves the sum.
    swapped = dict(items)
    train, parking = f"rail-{index}", f"parking-{index}"
    swapped[train], swapped[parking] = items[parking], items[train]
    changed = await flow.run(run_id=key + "-changed", claim=key, items=swapped)
    retry = await flow.run(
        run_id=key + "-retry", claim=key, items=dict(reversed(items.items()))
    )
    with flow.connect() as fresh:
        final, lines = receipt(fresh, key)
    if stored != await outcome(runtime.get_external_adapter(key).get_result()):
        raise RuntimeError(f"Original workflow outcome changed for {key}")
    if (final, lines) != before_retry or lines != (items if final == "posted" else {}):
        raise RuntimeError(f"Receipt mismatch for {key}")
    return dict(
        case=case,
        claim=key,
        workflow=result,
        stored=stored,
        at_return=at_return,
        worker=worker,
        withdrawal=withdrawal,
        decision=final,
        cents=sum(lines.values()),
        changed=changed,
        retry=retry,
    )


def show_error(record):
    return not (
        record.exc_info and isinstance(record.exc_info[1], WorkflowCancelledByUser)
    )


async def replay(repeat=1, *, verbose=False):
    if os.environ.get("DBOS__CLOUD") == "true":
        raise RuntimeError("This replay needs a local DBOS instance")
    rows = []
    with database() as connect, TemporaryDirectory(prefix="workflow-") as tmp:
        book = Path(tmp) / "system.sqlite"
        DBOS(
            config={
                "name": "expense",
                "run_admin_server": False,
                "enable_otlp": False,
                "log_level": "INFO" if verbose else "ERROR",
                "system_database_url": f"sqlite+pysqlite:///{book.as_posix()}?check_same_thread=false",
                "notification_listener_polling_interval_sec": 0.03,
            }
        )
        runtime = DBOSRuntime(
            polling_interval_sec=0.02, queue_polling_interval_sec=0.03
        )
        with connect(autocommit=True) as reader, ThreadPoolExecutor(2) as pool:
            create_tables(reader)
            flow = Expense(runtime, connect, pool)
            await runtime.launch()
            logger = logging.getLogger("dbos")
            if not verbose:
                logger.addFilter(show_error)
            try:
                for _ in range(repeat):
                    for case in CASES:
                        async with asyncio.timeout(35):
                            rows.append(
                                await trial(flow, runtime, reader, case, len(rows) + 1)
                            )
            finally:
                if not verbose:
                    logger.removeFilter(show_error)
                await runtime.destroy()
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", choices=range(1, 6), type=int, default=1)
    parser.add_argument(
        "--json", action="store_true", help="Write one JSON object per claim"
    )
    parser.add_argument(
        "--verbose", action="store_true", help="Include DBOS cancellation traces"
    )
    args = parser.parse_args()
    rows = asyncio.run(replay(args.repeat, verbose=args.verbose))
    if args.json:
        for row in rows:
            print(json.dumps(row))
    else:
        print(
            f"{'case':<20} {'workflow':<10} {'at_return':<10} {'decision':<10} {'cents':>5}"
        )
        for row in rows:
            print(
                "{case:<20} {workflow:<10} {at_return:<10} {decision:<10} {cents:>5}".format(
                    **row
                )
            )
        print(f"{len(rows)} claims, {sum(row['cents'] for row in rows)} cents posted")
