import unittest
from copy import deepcopy
from importlib.util import find_spec


@unittest.skipUnless(find_spec("agents"), "requires the OpenAI Agents SDK experiment dependencies")
class ReviewerFilterTests(unittest.TestCase):
    def setUp(self):
        from agents import Agent
        from sdk_model_input import make_reviewer_filter

        self.reviewer = Agent(name="Reviewer")
        self.filter = make_reviewer_filter(self.reviewer, "read_period")

    def test_removes_reader_call_pairs_only_from_model_input(self):
        from agents.run import CallModelData, ModelInputData

        items = [
            {"role": "user", "content": "Confirm fiscal period"},
            {"type": "function_call", "name": "read_period", "arguments": "{}", "call_id": "a7"},
            {"type": "function_call", "name": "read_amount", "arguments": "{}", "call_id": "k3"},
            {"type": "function_call_output", "call_id": "k3", "output": "391.035"},
            {"type": "function_call_output", "call_id": "a7", "output": "FY"},
            {"type": "function_call", "name": "read_period", "arguments": "{}", "call_id": "r1"},
            {"type": "function_call_output", "call_id": "r1", "output": "Q4"},
            {"type": "function_call", "name": "transfer_to_reviewer", "arguments": "{}", "call_id": "h9"},
            {"type": "function_call_output", "call_id": "h9", "output": "Transferred"},
            {"type": "mcp_approval_response", "approval_request_id": "req_1", "approve": True},
        ]
        snapshot = deepcopy(items)
        original = ModelInputData(input=items, instructions="Check the report")
        result = self.filter(CallModelData(model_data=original, agent=self.reviewer, context=None))
        self.assertEqual(result.input, [items[i] for i in (0, 2, 3, 7, 8, 9)])
        self.assertEqual(result.instructions, original.instructions)
        self.assertEqual(original.input, snapshot)

    def test_other_agent_keeps_the_same_input_even_with_matching_display_name(self):
        from agents import Agent
        from agents.run import CallModelData, ModelInputData

        original = ModelInputData(input=[
            {"type": "function_call", "name": "read_period", "arguments": "{}", "call_id": "x8"},
            {"type": "function_call_output", "call_id": "x8", "output": "FY"},
        ], instructions=None)
        other = Agent(name=self.reviewer.name)
        result = self.filter(CallModelData(model_data=original, agent=other, context=None))
        self.assertIs(result, original)
