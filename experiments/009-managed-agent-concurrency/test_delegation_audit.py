import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from smolagents.memory import CallbackRegistry, FinalAnswerStep

import audit
from replay import ManagerModel, MessageRole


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
        with patch.object(audit, "collect_case", return_value=(receipts, receipts)):
            status, results = self.run_audit("parallel_distinct")
        self.assertEqual(status, 1)
        result = results["parallel_distinct"]
        self.assertTrue(result["receipts_match_requests"])
        self.assertFalse(result["callbacks_match_receipts"])
        self.assertEqual(result["worker_final_answers"], {})

    def test_invalid_callback_payload_does_not_change_parent_receipts(self):
        callback = CallbackRegistry.callback
        invalid_payloads = {
            "no cell": "No cell returned",
            "multiple cells": 'CELL={"source_cell": "one"}\nCELL={"source_cell": "two"}',
            "malformed JSON": 'CELL={"source_cell": }',
            "non-text": {"source_cell": "net-sales-3"},
        }

        for label, payload in invalid_payloads.items():

            def with_invalid_callback_output(
                registry, step, *, payload=payload, **kwargs
            ):
                if isinstance(step, FinalAnswerStep):
                    step = FinalAnswerStep(payload)
                callback(registry, step, **kwargs)

            with self.subTest(payload=label):
                with patch.object(
                    CallbackRegistry, "callback", with_invalid_callback_output
                ):
                    status, results = self.run_audit("single")
                result = results["single"]
                self.assertEqual(status, 1)
                self.assertTrue(result["receipts_match_requests"])
                self.assertFalse(result["callbacks_match_receipts"])
                self.assertEqual(
                    result["parent_receipts"]["lookup-2024"]["source_cell"],
                    "net-sales-3",
                )
                self.assertEqual(
                    result["worker_final_answers"], {"lookup-2024": [None]}
                )

    def test_omitted_dispatch_fails_receipts_and_callback_coverage(self):
        generate = ManagerModel.generate

        def without_second_dispatch(model, messages, **kwargs):
            response = generate(model, messages, **kwargs)
            response.tool_calls = [
                call for call in response.tool_calls if call.id != "lookup-2023"
            ]
            return response

        with patch.object(ManagerModel, "generate", without_second_dispatch):
            status, results = self.run_audit("serial_shared")
        result = results["serial_shared"]
        self.assertEqual(status, 1)
        self.assertFalse(result["receipts_match_requests"])
        self.assertFalse(result["callbacks_match_receipts"])
        self.assertEqual(set(result["parent_receipts"]), {"lookup-2024"})
        self.assertEqual(set(result["worker_final_answers"]), {"lookup-2024"})

    def test_swapped_parent_model_call_ids_fail_receipts_only(self):
        generate = ManagerModel.generate

        def with_swapped_ids(model, messages, **kwargs):
            for message in messages:
                if message.role == MessageRole.TOOL_CALL:
                    content = message.content[0]
                    content["text"] = (
                        content["text"]
                        .replace("lookup-2024", "lookup-first")
                        .replace("lookup-2023", "lookup-2024")
                        .replace("lookup-first", "lookup-2023")
                    )
            return generate(model, messages, **kwargs)

        with patch.object(ManagerModel, "generate", with_swapped_ids):
            status, results = self.run_audit("serial_shared")
        result = results["serial_shared"]
        self.assertEqual(status, 1)
        self.assertFalse(result["receipts_match_requests"])
        self.assertTrue(result["callbacks_match_receipts"])
        self.assertEqual(
            result["parent_receipts"]["lookup-2024"]["source_cell"], "net-sales-3"
        )
        self.assertEqual(
            result["parent_model_input"]["lookup-2024"]["source_cell"], "net-sales-4"
        )
