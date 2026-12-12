from importlib.util import find_spec
from inspect import signature
import json
from pathlib import Path
import subprocess
import sys
import unittest


@unittest.skipUnless(find_spec("dbos"), "requires the DBOS experiment dependencies")
class DBOSRecoveryTests(unittest.TestCase):
    def test_replayed_reviews_stay_with_their_original_revision(self):
        from dbos import DBOS

        supports_keep = "keep_messages" in signature(DBOS.rewind_workflow).parameters
        run = subprocess.run(
            [sys.executable, "dbos_recovery.py"],
            cwd=Path(__file__).parent,
            stdout=subprocess.PIPE,
            check=True,
            timeout=90,
        )
        report = json.loads(run.stdout)
        self.assertIs(report["keep_messages_supported"], supports_keep)

        published = ([1], ["published"], "published", "net-sales-3")
        missing = ([], [], "awaiting_review", None)
        expected = {
            ("from_receive", False): missing,
            ("from_receive", True): missing,
            ("after_receive", False): published,
            ("after_receive", True): ([1], ["stale"], "awaiting_review", None),
        }
        if supports_keep:
            expected["keep_messages", False] = published
            expected["keep_messages", True] = ([1, 2], ["stale", "revise"], "revise", None)

        cases = report["cases"]
        self.assertCountEqual([(case["policy"], case["revised"]) for case in cases], expected.keys())
        for case in cases:
            key = case["policy"], case["revised"]
            with self.subTest(policy=key[0], revised=key[1]):
                self.assertEqual(case["revision"], 2 if case["revised"] else 1)
                self.assertEqual(
                    (case["received"], case["outcomes"], case["status"], case["published_cell"]),
                    expected[key],
                )
