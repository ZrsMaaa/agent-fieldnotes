"""Replay overlapping AG2 reviews against independently held financial evidence."""

import argparse
import asyncio
import json
import sys
from decimal import Decimal
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from ag2 import Agent

from handoff import RuleConfig, review
from replay import CITATION
from review_store import ReviewStore
from revision_worker import run_revision

HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parent / "006-claim-check"
sys.path.insert(0, str(HERE.parents[1]))
from claimcheck import DIMENSIONS, UNIT_SCALE, verify


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def research(job):
    claim = job["draft"]
    if "feedback" not in job:
        return claim

    # Correct only the dimensions the reviewer actually reported. The other
    # dimensions remain those of the draft when searching for a replacement cell.
    criteria = {field: claim[field] for field in DIMENSIONS}
    for mismatch in job["feedback"]:
        prefix, _, field = mismatch.partition(".")
        if prefix == "target" and field in criteria:
            criteria[field] = job["target"][field]
    cells = [cell for cell in job["evidence"]["cells"]
             if all(cell[field] == value for field, value in criteria.items())]
    if len(cells) != 1:
        raise ValueError(f"Cannot identify a unique cell for {criteria}")
    cell = cells[0]
    amount = Decimal(cell["amount"]) * UNIT_SCALE[cell["unit"]] / UNIT_SCALE[claim["unit"]]
    return {**criteria, "amount": format(amount, "f"), "unit": claim["unit"],
            "citation": {"source_url": job["evidence"]["source_url"], "cell_id": cell["id"]}}


async def ask(agent, payload):
    reply = await agent.ask(json.dumps(payload))
    return json.loads(reply.body)


def require(actual, expected):
    if actual != expected:
        raise AssertionError(f"Expected {expected!r}, got {actual!r}")


def reviewer_for(evidence):
    def check(ticket):
        verdict = verify(evidence, ticket["candidate"], ticket["target"])
        return {"ticket": ticket, "verdict": verdict}

    return Agent("reviewer", config=RuleConfig(check))


def apply_verdict(store, response):
    ticket, verdict = response["ticket"], response["verdict"]
    decision = "accept" if verdict["status"] == "verified" else "revise"
    feedback = None
    if decision == "revise":
        feedback = verdict["mismatches"] or [verdict["reason"]]
    effect = store.decide(ticket, decision, feedback=feedback)
    return {"revision": ticket["revision"], "digest": ticket["digest"], "decision": decision,
            "status": verdict["status"], "mismatches": verdict["mismatches"], "effect": effect}


async def correct_period(store, researcher, *, ttl_seconds=120, timeout_seconds=300):
    task = "apple-annual"
    target = load("annual-question.json")
    evidence = load("apple.json")
    reviewer = reviewer_for(evidence)
    store.start(task, target)
    draft = await ask(researcher, {"draft": load("quarter-answer.json")})
    first = store.submit(task, 0, draft)
    first_result = apply_verdict(store, await ask(reviewer, first))
    require((first_result["mismatches"], first_result["effect"]), (["target.period"], "revise"))
    require(store.result(task)["published"], None)

    without_feedback = await ask(researcher, {"draft": draft, "feedback": [], "target": target, "evidence": evidence})
    require(verify(evidence, without_feedback, target)["mismatches"], ["target.period"])
    async def generate(job):
        returned = job["ticket"]
        return await ask(researcher, {"draft": returned["candidate"], "feedback": job["feedback"],
                                      "target": returned["target"], "evidence": evidence})

    second = await run_revision(store, task, first["revision"], generate, ttl_seconds=ttl_seconds,
                                timeout_seconds=timeout_seconds)
    if second is None:
        raise RuntimeError(f"No revision is available to claim for {task}")
    second_result = apply_verdict(store, await ask(reviewer, second))
    published = store.result(task)["published"]
    require(second_result["effect"], "published")
    require(published, load("correct-year.json"))
    return {"reviews": [first_result, second_result], "period_without_feedback": without_feedback["period"],
            "published": published}


async def overlap(store, researcher, task_id, replacement, expected_effect):
    evidence = load("new-issuer/evidence.json")
    target = {"issuer": "AMZN", "metric": "revenue", "fiscal_year": 2024, "period": "FY"}
    reviewer = reviewer_for(evidence)
    store.start(task_id, target)
    draft = await ask(researcher, {"draft": load("model-answers.json")[0]})
    first = store.submit(task_id, 0, draft)
    # A's review and B's drafting overlap. Deliver A's response only after
    # submitting B, independently of which Agent.ask returns first.
    first_check, next_draft = await asyncio.gather(ask(reviewer, first),
                                                   ask(researcher, {"draft": replacement}))
    second = store.submit(task_id, first["revision"], next_draft)
    delayed = apply_verdict(store, first_check)
    require((delayed["decision"], delayed["effect"]), ("accept", "stale"))
    after_stale = store.result(task_id)["published"]
    require(after_stale, None)
    current = apply_verdict(store, await ask(reviewer, second))
    require(current["effect"], expected_effect)
    published = store.result(task_id)["published"]
    require(published, next_draft if expected_effect == "published" else None)
    return {"delayed": delayed, "published_after_delayed": after_stale,
            "current": current, "published": published}


async def run(store):
    researcher = Agent("researcher", config=RuleConfig(research))
    legacy_reviewer = Agent("legacy_reviewer", config=RuleConfig(review))
    apple = load("correct-year.json")
    legacy = {"year": apple["fiscal_year"], "amount": apple["amount"], "unit": apple["unit"], "citation": CITATION}
    old = await ask(legacy_reviewer, {"requested_year": 2024, "candidate": legacy})
    require(old, {"decision": "revise", "failed_checks": ["amount_in_usd_million"]})

    original = load("model-answers.json")[0]
    equivalent = {**original, "unit": "USD million", "amount": format(Decimal(original["amount"]) * 1000, "f")}
    correct = await correct_period(store, researcher)
    fresh = await overlap(store, researcher, "amazon-equivalent", equivalent, "published")
    # A stale approval must also be harmless when B itself cannot pass review.
    bad = await overlap(store, researcher, "amazon-wrong-period", load("model-answers.json")[1], "revise")
    require(bad["current"]["mismatches"], ["target.fiscal_year", "target.period"])
    return {"framework": f"ag2 {version('ag2')}", "real_model_calls": 0, "legacy_equivalent_unit": old,
            "annual_correction": correct, "overlap_valid_replacement": fresh, "overlap_wrong_replacement": bad}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Print decisions, revision digests and published answers")
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        result = asyncio.run(run(ReviewStore(Path(directory) / "reviews.sqlite")))
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(result["framework"], "| deterministic offline agents")
        print("Legacy equivalent USD billion:", result["legacy_equivalent_unit"]["decision"])
        annual = result["annual_correction"]
        print("Apple FY:", annual["reviews"][0]["mismatches"], "->",
              annual["reviews"][1]["effect"], annual["published"]["amount"], annual["published"]["unit"])
        for case in ("overlap_valid_replacement", "overlap_wrong_replacement"):
            trace = result[case]
            print(case, "| delayed:", trace["delayed"]["effect"], "| current:", trace["current"]["effect"])


if __name__ == "__main__":
    main()
