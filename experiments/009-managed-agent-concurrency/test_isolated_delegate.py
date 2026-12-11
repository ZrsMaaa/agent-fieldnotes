import unittest

from smolagents import Model, ToolCallingAgent

from isolated_delegate import IsolatedDelegate
from replay import answer, call


class ReturnSourceCell(Model):
    def generate(self, messages, **kwargs):
        return answer(call("report", "final_answer", answer="source_cell"))


class IsolatedDelegateTests(unittest.TestCase):
    def test_additional_inputs_belong_to_the_current_invocation(self):
        def make_agent():
            return ToolCallingAgent(
                name="reader",
                description="Read the source cell.",
                tools=[],
                model=ReturnSourceCell(),
                verbosity_level=-1,
            )

        delegate = IsolatedDelegate("reader", "Read the source cell.", make_agent)
        with_cell = delegate("Report", additional_args={"source_cell": "net-sales-3"})
        without_cell = delegate("Report")
        self.assertIn("net-sales-3", with_cell)
        self.assertIn("source_cell", without_cell)
        self.assertNotIn("net-sales-3", without_cell)
