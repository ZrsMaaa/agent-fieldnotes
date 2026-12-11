"""Run or replay a two-role model handoff while an earlier review is in flight."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

from review_store import ReviewStore
from revision_worker import run_revision

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from claimcheck import verify


REVIEW = """Review the candidate against the original target and the supplied financial table.
Return one JSON object with decision (accept or revise) and feedback (a short, specific reason).
Check the period and citation as well as the normalized monetary amount."""
RESEARCH = """Revise the previous financial claim using the review feedback, original target and table.
Return only one JSON object in the same schema as the previous claim, with a decimal string for amount.
Use the exact source_url and cell_id for your chosen cell."""


def canonical(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def completion(model, role, request):
    """Send only the public table, task and candidate to the selected gateway model."""
    url = "https://ai.semi-tech.com/v1/chat/completions"
    key = os.environ["SEMITECH_GPT6_SOL_API_KEY"]
    body = {"model": model, "temperature": 0, "messages": [
        {"role": "system", "content": REVIEW if role == "reviewer" else RESEARCH},
        {"role": "user", "content": canonical(request)}]}
    req = Request(url, data=canonical(body).encode(), headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with urlopen(req, timeout=90) as response:
        data = json.load(response)
    message = data["choices"][0]["message"]["content"].strip()
    if message.startswith("```"):
        message = message.split("\n", 1)[1].removesuffix("```").strip()
    return {"model": data.get("model", model), "answer": json.loads(message)}


async def revise_returned(store, task_id, expected_revision, table, call, *, ttl_seconds=120, timeout_seconds=300):
    """Claim a returned revision and submit its model-generated replacement, or skip it."""
    async def generate(job):
        returned = job["ticket"]
        return await call("researcher", {"target": returned["target"], "table": table,
                          "previous": returned["candidate"], "feedback": job["feedback"]})

    return await run_revision(store, task_id, expected_revision, generate, ttl_seconds=ttl_seconds,
                              timeout_seconds=timeout_seconds)


async def trial(db, call):
    source = HERE.parent / "006-claim-check"
    def read(name):
        return json.loads((source / name).read_text(encoding="utf-8"))
    target, table = read("annual-question.json"), read("apple.json")
    task = "apple-annual-sales"
    db.start(task, target)
    decisions = []

    async def review(ticket):
        payload = {"target": ticket["target"], "table": table, "candidate": ticket["candidate"]}
        reply = await call("reviewer", payload)
        if reply.get("decision") not in ("revise", "accept") or not isinstance(reply.get("feedback"), str):
            raise ValueError("Malformed model review")
        return ticket, reply

    def apply(reviewed):
        ticket, reply = reviewed
        verdict = verify(table, ticket["candidate"], ticket["target"])
        decision = reply["decision"] if verdict["status"] == "verified" else "revise"
        feedback = reply["feedback"] if decision == "revise" else None
        if decision != reply["decision"]:
            detail = ", ".join(verdict["mismatches"]) or verdict["reason"]
            feedback = f"Evidence check failed: {detail}"
        result = db.decide(ticket, decision, feedback=feedback)
        decisions.append({"revision": ticket["revision"], "model_decision": reply["decision"],
                          "evidence_check": verdict["status"], "store": result})
        return result

    first = db.submit(task, 0, read("correct-year.json"))
    initial_request = asyncio.create_task(review(first))
    # Give the reviewer an opportunity to start, then install a known wrong-period draft.
    # Delivery of the first response is intentionally held until the second commit.
    await asyncio.sleep(0)
    second = db.submit(task, 1, read("quarter-answer.json"))
    if apply(await initial_request) != "stale" or db.result(task)["published"] is not None:
        raise RuntimeError("An earlier review altered the published answer")
    if apply(await review(second)) != "revise":
        raise RuntimeError("Expected a revision request for the wrong-period draft")

    third = await revise_returned(ReviewStore(db.path), task, second["revision"], table, call)
    if third is None:
        raise RuntimeError(f"No revision is available to claim for {task}")
    apply(await review(third))
    return {"decisions": decisions, "final": db.result(task)}


async def run(args):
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

    with TemporaryDirectory() as tmp:
        result = await trial(ReviewStore(Path(tmp) / "review.db"), call)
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
    args = parser.parse_args()
    if args.live and args.record.exists():
        parser.error("Pass a new --record path for a live run")
    asyncio.run(run(args))
