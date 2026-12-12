"""Run or replay a two-role model handoff while an earlier review is in flight."""

import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

from model_call_journal import (
    MissingOriginalEvidence,
    ModelCallJournal,
    UncertainModelCall,
)
from review_store import ReviewStore
from revision_worker import finish_store_write, run_revision

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from claimcheck import verify

HERE = Path(__file__).resolve().parent

REVIEW = """Review the candidate against the original target and the supplied financial table.
Return one JSON object with decision (accept or revise) and feedback (a short, specific reason).
Check the period and citation as well as the normalized monetary amount."""
RESEARCH = """Revise the previous financial claim using the review feedback, original target and table.
Return only one JSON object in the same schema as the previous claim, with a decimal string for amount.
Use the exact source_url and cell_id for your chosen cell."""


def canonical(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


GATEWAY = "https://ai.semi-tech.com/v1/chat/completions"
TASK = "apple-annual-sales"
LEGACY_TABLE_SHA256 = "1ab4c4c7af8e0de9555ac7a485f4cecc0f20acf7daa9e8f504298afc8ac3abc0"


class RevisionUnavailable(RuntimeError):
    """Another worker owns the returned draft or has already replaced it."""


def completion_body(model, role, request):
    return {"model": model, "temperature": 0, "messages": [
        {"role": "system", "content": REVIEW if role == "reviewer" else RESEARCH},
        {"role": "user", "content": canonical(request)}]}


def completion(model, role, request):
    """Send only the public table, task and candidate to the selected gateway model."""
    key = os.environ["SEMITECH_GPT6_SOL_API_KEY"]
    req = Request(GATEWAY, data=canonical(completion_body(model, role, request)).encode(), headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with urlopen(req, timeout=90) as response:
        data = json.load(response)
    message = data["choices"][0]["message"]["content"].strip()
    if message.startswith("```"):
        message = message.split("\n", 1)[1].removesuffix("```").strip()
    return {"model": data.get("model", model), "answer": json.loads(message)}


async def revise_returned(store, task_id, expected_revision, table, call, *, model=None, provider=GATEWAY,
                          retry_attempt=None, ttl_seconds=120, timeout_seconds=300):
    """With a model identity, recover a saved answer or surface an unconfirmed dispatch.

    provider identifies the transport and its configuration for custom callbacks.
    Omit model for the original callback-only, retry-on-takeover behavior.
    """
    if model is not None and (not isinstance(model, str) or not model.strip()
                              or not isinstance(provider, str) or not provider.strip()):
        raise ValueError("A durable call needs a nonempty model and provider identity")
    if retry_attempt is not None and model is None:
        raise ValueError("retry_attempt requires a model identity")
    journal = ModelCallJournal(store.path) if model is not None else None

    def request_for(job):
        ticket = job["ticket"]
        return {"target": ticket["target"], "table": table,
                "previous": ticket["candidate"], "feedback": job["feedback"]}

    def prepare(db, job):
        # Freeze the caller's table as part of the recorded generation input.
        payload = json.loads(canonical(request_for(job)))
        descriptor = {"provider": provider, "body": completion_body(model, "researcher", payload)}
        job["attempt"], job["answer"] = journal.begin_in(db, task_id, expected_revision, descriptor,
                                                         retry_attempt=retry_attempt)
        job["payload"] = payload

    async def generate(job):
        if journal is None:
            return await call("researcher", json.loads(canonical(request_for(job))))
        if job["attempt"] is None:
            return job["answer"]
        answer = await call("researcher", job["payload"])
        await finish_store_write(journal.complete, task_id, expected_revision, job["attempt"], answer)
        return answer

    return await run_revision(store, task_id, expected_revision, generate, prepare=prepare if journal else None,
                              ttl_seconds=ttl_seconds, timeout_seconds=timeout_seconds)


async def review_ticket(ticket, table, call):
    # A callback can normalize its own table without changing ClaimCheck's evidence.
    payload = {"target": ticket["target"], "table": json.loads(canonical(table)), "candidate": ticket["candidate"]}
    reply = await call("reviewer", payload)
    if reply.get("decision") not in ("revise", "accept") or not isinstance(reply.get("feedback"), str):
        raise ValueError("Malformed model review")
    return ticket, reply


def apply_review(db, table, reviewed):
    ticket, reply = reviewed
    verdict = verify(table, ticket["candidate"], ticket["target"])
    decision = reply["decision"] if verdict["status"] == "verified" else "revise"
    feedback = reply["feedback"] if decision == "revise" else None
    if decision != reply["decision"]:
        detail = ", ".join(verdict["mismatches"]) or verdict["reason"]
        feedback = f"Evidence check failed: {detail}"
    result = db.decide(ticket, decision, feedback=feedback)
    return {"revision": ticket["revision"], "model_decision": reply["decision"],
            "evidence_check": verdict["status"], "store": result}


def fixture(name):
    return json.loads((HERE.parent / "006-claim-check" / name).read_bytes())


def create_trial_database(path):
    """Expose the database only after the first draft is committed and all handles closed."""
    with TemporaryDirectory(dir=path.parent, prefix=".handoff-") as directory:
        staged = Path(directory) / "review.sqlite"
        store = ReviewStore(staged)
        store.start(TASK, fixture("annual-question.json"))
        store.submit(TASK, 0, fixture("correct-year.json"))
        table = fixture("apple.json")
        ModelCallJournal(staged).save_evidence(TASK, table)
        # Neither operation replaces a file created by a competing starter.
        if os.name == "nt":
            os.rename(staged, path)
        else:
            os.link(staged, path)
    return table


def open_trial_database(path):
    """Recognize the stored task before ReviewStore can initialize or migrate a database."""
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            target = db.execute("SELECT target FROM tasks WHERE id = ?", (TASK,)).fetchone()
            db.execute("SELECT task_id, revision, candidate, decision FROM revisions LIMIT 0")
        if target is not None and json.loads(target[0]) == fixture("annual-question.json"):
            return ReviewStore(path)
    except (sqlite3.DatabaseError, ValueError, TypeError) as error:
        raise ValueError(f"Cannot resume this review database: {error}") from error
    raise ValueError("The database does not contain the Apple annual-sales trial")


async def trial(db, call, *, model=None, provider=GATEWAY, table=None):
    target = fixture("annual-question.json")
    if table is None:
        table = fixture("apple.json")
    task = TASK
    db.start(task, target)
    journal = ModelCallJournal(db.path)
    journal.save_evidence(task, table)
    table = journal.original_evidence(task)

    first = db.submit(task, 0, fixture("correct-year.json"))
    initial_request = asyncio.create_task(review_ticket(first, table, call))
    # Give the reviewer an opportunity to start, then install a known wrong-period draft.
    # Delivery of the first response is intentionally held until the second commit.
    try:
        await asyncio.sleep(0)
        second = db.submit(task, 1, fixture("quarter-answer.json"), require_pending=True)
    except BaseException:
        initial_request.cancel()
        await asyncio.gather(initial_request, return_exceptions=True)
        raise
    earlier = apply_review(db, table, await initial_request)
    if earlier["store"] != "stale" or db.result(task)["published"] is not None:
        raise RuntimeError("An earlier review altered the published answer")
    returned, state = await _review_current(db, second, table, call)
    if state["status"] != "revise":
        raise RuntimeError("Expected a revision request for the wrong-period draft")

    third = await revise_returned(ReviewStore(db.path), task, second["revision"], table, call,
                                  model=model, provider=provider)
    if third is None:
        raise RuntimeError(f"No revision is available to claim for {task}")
    final, state = await _review_current(db, third, table, call)
    return {"decisions": [earlier, returned, final], "final": state}


async def _review_current(store, ticket, table, call):
    revision = ticket["revision"]
    # An idempotent submit can return a historical receipt.
    if store.pending(TASK) != ticket:
        raise ValueError(f"Cannot review revision {revision}: it is no longer pending")
    reviewed = await review_ticket(ticket, table, call)
    decision = apply_review(store, table, reviewed)
    outcome = decision["store"]
    if outcome not in ("published", "revise", "duplicate"):
        raise ValueError(f"Review of revision {revision} was rejected: {outcome}")
    state = store.result(TASK)
    if state["revision"] != revision:
        raise ValueError(f"Task advanced past reviewed revision {revision}")
    return decision, state


async def resume_trial(store, call, model, retry_attempt):
    """Resume the observed draft, allowing at most one researcher replacement."""
    state = store.result(TASK)
    if state["status"] == "published":
        return state
    pending = None
    if state["status"] == "awaiting_review":
        pending = store.pending(TASK)
        if pending is None or pending["revision"] != state["revision"]:
            raise ValueError(f"Task changed while resuming revision {state['revision']}")
    journal = ModelCallJournal(store.path)
    try:
        table = journal.original_evidence(TASK)
    except MissingOriginalEvidence:
        # Only the known initial states can predate both the snapshot and a model decision.
        if state["revision"] != 0 and not (pending and pending["revision"] == 1
                                            and pending["candidate"] == fixture("correct-year.json")):
            raise
        table = fixture("apple.json")
        if hashlib.sha256(canonical(table).encode()).hexdigest() != LEGACY_TABLE_SHA256:
            raise ValueError("Cannot resume: the current table differs from the trial's original evidence")
        journal.save_evidence(TASK, table)
    if pending is None and state["revision"] == 0:
        # Older databases could expose a task before its first draft was written.
        pending = store.submit(TASK, 0, fixture("correct-year.json"))
    if pending and pending["revision"] == 1 and pending["candidate"] == fixture("correct-year.json"):
        # The initial review would be stale once this planned replacement exists.
        pending = store.submit(TASK, 1, fixture("quarter-answer.json"), require_pending=True)
    if pending is not None:
        _, state = await _review_current(store, pending, table, call)
        # Only the deliberately injected quarterly draft is repaired in this same run.
        if (state["status"] != "revise" or pending["revision"] != 2
                or pending["candidate"] != fixture("quarter-answer.json")):
            return state

    # claim_revision checks this exact revision under the write lock. Looking up
    # the latest return here could silently take another worker's next draft.
    revision = state["revision"]
    replacement = await revise_returned(store, TASK, revision, table, call,
                                         model=model, retry_attempt=retry_attempt)
    if replacement is None:
        raise RevisionUnavailable(f"Cannot claim revision {revision}: another worker owns or advanced it")
    _, state = await _review_current(store, replacement, table, call)
    return state


async def run(args):
    if args.resume and (args.database is None or not args.live):
        raise ValueError("--resume requires --database and --live")
    if args.retry_attempt and not args.resume:
        raise ValueError("--retry-attempt is only valid with --resume")
    if args.resume and not args.database.is_file():
        raise ValueError("The review database to resume does not exist")
    database = args.database
    initial_table = None
    if not args.resume:
        if args.live and args.record.exists():
            raise ValueError("Pass a new --record path for a live run")
        if args.live and database is None:
            database = args.record.with_name(args.record.name + ".sqlite")
        if database is not None:
            if database.resolve() == args.record.resolve():
                raise ValueError("Choose different paths for the database and the JSON record")
            initial_table = create_trial_database(database)
            if args.live:
                print(f"Review database: {database}", file=sys.stderr, flush=True)
    if args.live:
        calls = []
        async def call(role, payload):
            reply = await asyncio.to_thread(completion, args.model, role, payload)
            calls.append({"role": role, "request": payload, **reply})
            return reply["answer"]
    else:
        record = json.loads(args.record.read_text(encoding="utf-8"))
        pending = iter(record["calls"])
        async def call(role, payload):
            item = next(pending, None)
            if item is None or item["role"] != role or canonical(item["request"]) != canonical(payload):
                raise ValueError("Recorded role or input differs from replay")
            return item["answer"]

    if args.resume:
        result = await resume_trial(open_trial_database(args.database), call, args.model, args.retry_attempt)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if result["status"] != "published":
            raise SystemExit("The recovered attempt ended without a published answer")
        return

    with TemporaryDirectory() as tmp:
        result = await trial(ReviewStore(database or Path(tmp) / "review.db"), call, table=initial_table,
                             model=args.model if args.live else record.get("requested_model"),
                             provider=GATEWAY if args.live else "recorded-gateway-replay")
    if args.live:
        receipt = {"requested_model": args.model, "calls": calls, "result": result}
        # Refuse to overwrite a previous observation.
        with args.record.open("x", encoding="utf-8", newline="\n") as out:
            json.dump(receipt, out, indent=2, ensure_ascii=False)
            out.write("\n")
    elif next(pending, None) is not None or result != record["result"]:
        raise ValueError("Replay differs from the recorded run")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result["final"]["status"] != "published":
        raise SystemExit("The run ended without a published answer")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Query the gateway and save a new record")
    parser.add_argument("--model", default="gpt-6.1-sol-fast")
    parser.add_argument("--record", type=Path, default=HERE / "model-handoff.json")
    parser.add_argument("--database", type=Path, help="Review and model journal path (live default: RECORD.sqlite)")
    parser.add_argument("--resume", action="store_true", help="Recover the live researcher's revision for review")
    parser.add_argument("--retry-attempt", help="Authorize resending a specific attempt whose outcome is unknown")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except UncertainModelCall as error:
        parser.exit(2, f"{error}\nTo authorize the resend, add --retry-attempt {error.attempt} to --resume.\n")
    except (FileExistsError, ValueError, RevisionUnavailable) as error:
        parser.exit(2, f"{error}\n")
