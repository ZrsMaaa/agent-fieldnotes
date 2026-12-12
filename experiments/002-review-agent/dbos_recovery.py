"""Replay reviews after a failed DBOS workflow and a worker restart."""

from contextlib import contextmanager
from importlib.metadata import version
from inspect import signature
import json
from multiprocessing import get_context
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from dbos import DBOS, SetWorkflowID

from review_store import ReviewStore

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from claimcheck import verify


def load(name):
    return json.loads((ROOT / "experiments" / "006-claim-check" / name).read_bytes())


def review(ticket):
    verdict = verify(load("apple.json"), ticket["candidate"], ticket["target"])
    return {
        "ticket": ticket,
        "decision": "accept" if verdict["status"] == "verified" else "revise",
    }


@DBOS.step(name="wait_for_publisher")
def check_publisher(directory):
    if not (directory / "ready").exists():
        raise RuntimeError("publisher offline")


@DBOS.step()
def apply_decisions(directory, messages):
    store = ReviewStore(directory / "reviews.sqlite")
    return [store.decide(**message) for message in messages]


@DBOS.workflow()
def publish(directory):
    first = DBOS.recv("decision", timeout_seconds=3)
    check_publisher(directory)
    second = DBOS.recv("decision", timeout_seconds=0)
    messages = [message for message in (first, second) if message is not None]
    return {
        "received": [message["ticket"]["revision"] for message in messages],
        "outcomes": apply_decisions(directory, messages),
    }


@contextmanager
def runtime(directory):
    DBOS(config={
        "name": "review-recovery",
        "system_database_url": f"sqlite:///{(directory / 'workflow.sqlite').as_posix()}",
        "log_level": "CRITICAL",
    })
    DBOS.launch()
    try:
        yield
    finally:
        DBOS.destroy()


def cut_steps(task_id, *, load_output):
    # recv may also record a DBOS.sleep for its timeout.
    steps = DBOS.list_workflow_steps(task_id, load_output=load_output)
    (read,) = [step for step in steps if step["function_name"] == "DBOS.recv"]
    (failed,) = [step for step in steps if step["function_name"] == "wait_for_publisher"]
    return read, failed


def prepare(directory, cases):
    with runtime(directory):
        store = ReviewStore(directory / "reviews.sqlite")
        for task_id, _, revised in cases:
            store.start(task_id, load("annual-question.json"))
            approval = review(store.submit(task_id, 0, load("correct-year.json")))
            with SetWorkflowID(task_id):
                handle = DBOS.start_workflow(publish, directory)
            DBOS.send(task_id, approval, "decision")
            try:
                handle.get_result()
            except RuntimeError as error:
                if str(error) != "publisher offline":
                    raise
            else:
                raise AssertionError("The first run should fail before publishing")

            # Confirm the first decision was durably read before sending another.
            read, failed = cut_steps(task_id, load_output=True)
            if read["output"] != approval or failed["error"] is None:
                raise AssertionError(f"Unexpected steps for {task_id}: {read}, {failed}")
            if revised:
                replacement = store.submit(task_id, 1, load("wrong-period.json"))
                DBOS.send(task_id, review(replacement), "decision")


def run(directory):
    supports_keep = "keep_messages" in signature(DBOS.rewind_workflow).parameters
    policies = ["from_receive", "after_receive"]
    if supports_keep:
        policies.append("keep_messages")
    cases = [
        (f"{policy}-{int(revised)}", policy, revised)
        for policy in policies for revised in (False, True)
    ]
    worker = get_context("spawn").Process(target=prepare, args=(directory, cases))
    worker.start()
    try:
        worker.join(timeout=45)
        if worker.is_alive():
            raise TimeoutError("The initial review worker did not stop")
        if worker.exitcode:
            raise RuntimeError(f"Initial worker exited with {worker.exitcode}")
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join()
        worker.close()

    # No decision is passed into this process. Read the cut from DBOS history.
    (directory / "ready").touch()
    rows = []
    with runtime(directory):
        store = ReviewStore(directory / "reviews.sqlite")
        for task_id, policy, revised in cases:
            read, failed = cut_steps(task_id, load_output=False)
            cut = failed if policy == "after_receive" else read
            options = {"keep_messages": True} if policy == "keep_messages" else {}
            replay = DBOS.rewind_workflow(task_id, start_step=cut["function_id"], **options)
            delivery = replay.get_result()
            result = store.result(task_id)
            published = result["published"]
            rows.append({
                "policy": policy, "revised": revised, **delivery,
                "revision": result["revision"], "status": result["status"],
                "published_cell": published["citation"]["cell_id"] if published else None,
            })
    return {"dbos": version("dbos"), "keep_messages_supported": supports_keep, "cases": rows}


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        print(json.dumps(run(Path(tmp)), indent=2))
