import tempfile
import unittest
from pathlib import Path

from booking_crash import BOUNDARIES, CLAIM_ID, CRASH_CODE, run_crash_trial


class BookingCrashTests(unittest.IsolatedAsyncioTestCase):
    async def test_process_exit_before_and_after_commit(self):
        expected_receipt = {
            "status": "booked",
            "claim_id": CLAIM_ID,
            "total_cents": 5500,
            "receipts": [
                {"receipt_id": "meal-17", "cents": 2000},
                {"receipt_id": "meal-19", "cents": 2000},
                {"receipt_id": "parking-4", "cents": 500},
                {"receipt_id": "rail-104", "cents": 1000},
            ],
        }
        for boundary in BOUNDARIES:
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as directory:
                result = await run_crash_trial(Path(directory), boundary)
                self.assertEqual(result["exit"]["code"], CRASH_CODE)
                self.assertEqual(result["exit"]["client_status"], "UNAVAILABLE")
                self.assertEqual(result["exit"]["boundary"], boundary)
                self.assertTrue(result["retry"]["task_id"])
                self.assertEqual(result["retry"]["status"], "OK")
                self.assertEqual(result["after_retry"], expected_receipt)
                self.assertEqual(result["ledger"], {"count": 1, "total_cents": 5500})
                if boundary == "before_commit":
                    self.assertEqual(result["exit"]["pending_rows"], 4)
                    self.assertEqual(
                        result["before_retry"],
                        {"status": "not_found", "claim_id": CLAIM_ID},
                    )
                    self.assertEqual(result["retry"]["booking"], "booked")
                else:
                    self.assertEqual(result["exit"]["booking"], "booked")
                    self.assertEqual(result["before_retry"], expected_receipt)
                    self.assertEqual(result["retry"]["booking"], "already_booked")
