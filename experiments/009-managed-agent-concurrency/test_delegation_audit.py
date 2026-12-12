import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import audit


class DelegationAuditTests(unittest.TestCase):
    def run_audit(self, *modes):
        args = [arg for mode in modes for arg in ("--mode", mode)]
        output = io.StringIO()
        with redirect_stdout(output):
            status = audit.main(args)
        return status, json.loads(output.getvalue())["modes"]

    def test_single_serial_distinct_and_factory_deliver_one_callback_per_request(self):
        status, results = self.run_audit(
            "single", "serial_shared", "parallel_distinct", "parallel_factory"
        )
        self.assertEqual(status, 0)
        for mode, result in results.items():
            expected = {"lookup-2024": ["net-sales-3"]}
            if mode != "single":
                expected["lookup-2023"] = ["net-sales-4"]
            with self.subTest(mode=mode):
                self.assertEqual(
                    {
                        call_id: [cell["source_cell"] for cell in cells]
                        for call_id, cells in result["worker_final_answers"].items()
                    },
                    expected,
                )

    @unittest.skipUnless(audit.__version__ == "1.26.0", "smolagents 1.26.0 control")
    def test_pinned_release_reports_both_shared_callbacks_under_the_second_task(self):
        status, results = self.run_audit("parallel_shared")
        self.assertEqual(status, 1)
        result = results["parallel_shared"]
        self.assertFalse(result["receipts_match_requests"])
        self.assertFalse(result["callbacks_match_receipts"])
        self.assertEqual(list(result["worker_final_answers"]), ["lookup-2023"])
        self.assertEqual(
            [
                cell["source_cell"]
                for cell in result["worker_final_answers"]["lookup-2023"]
            ],
            ["net-sales-4", "net-sales-4"],
        )

    def test_correct_parent_receipts_alone_do_not_pass_the_audit(self):
        cells = audit.replay_cells(audit.SOURCE)
        receipts = {f"lookup-{year}": cell for year, cell in cells.items()}
        # Supply successful parent results without delivering a worker callback.
        with patch.object(audit, "run_case", return_value=receipts):
            status, results = self.run_audit("parallel_distinct")
        self.assertEqual(status, 1)
        result = results["parallel_distinct"]
        self.assertTrue(result["receipts_match_requests"])
        self.assertFalse(result["callbacks_match_receipts"])
        self.assertEqual(result["worker_final_answers"], {})
