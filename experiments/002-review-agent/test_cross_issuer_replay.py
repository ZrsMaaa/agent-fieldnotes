"""Replay two recorded model repairs of annual claims citing another issuer."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from model_handoff import HERE, RESEARCH, canonical, revise_returned
from claimcheck import verify
from review_store import ReviewStore


def fixture(name):
    return json.loads((HERE.parent / "006-claim-check" / name).read_bytes())


class CrossIssuerReplayTests(unittest.TestCase):
    def test_recorded_repairs_match_public_tables_and_published_revisions(self):
        record = json.loads((HERE / "cross-issuer-model.json").read_bytes())
        annual = fixture("annual-question.json")
        cases = [
            ("AAPL", fixture("apple.json"), fixture("model-answers.json")[0]),
            ("AMZN", fixture("new-issuer/evidence.json"), fixture("correct-year.json")),
        ]
        with TemporaryDirectory() as directory:
            store = ReviewStore(Path(directory) / "review.db")
            for (issuer, table, draft), row in zip(cases, record["cases"], strict=True):
                with self.subTest(issuer=issuer):
                    target = {**annual, "issuer": issuer}
                    task = f"target-{issuer}"
                    self.assertEqual(row["target_issuer"], issuer)
                    store.start(task, target)
                    first = store.submit(task, 0, draft)
                    before = verify(table, draft, target)
                    self.assertEqual(before, row["before_verdict"])
                    self.assertEqual(before["reason"], "source_not_found")
                    self.assertEqual(store.decide(first, "revise", feedback=[before["reason"]]), "revise")
                    self.assertEqual(store.result(task), row["before_state"])

                    async def replay(role, payload):
                        self.assertEqual(role, "researcher")
                        self.assertEqual(row["request"], {
                            "model": "gpt-6.1-sol-fast", "temperature": 0,
                            "messages": [{"role": "system", "content": RESEARCH},
                                         {"role": "user", "content": canonical(payload)}],
                        })
                        return row["response"]["answer"]

                    ticket = asyncio.run(revise_returned(ReviewStore(store.path), task, 1, table, replay))
                    checked = verify(table, ticket["candidate"], target)
                    self.assertEqual(checked, row["after_verdict"])
                    self.assertEqual(checked["status"], "verified")
                    self.assertEqual(store.decide(ticket, "accept"), row["review_outcome"])
                    self.assertEqual(store.result(task), row["after_state"])
