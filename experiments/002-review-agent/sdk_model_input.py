"""Select the tool history sent to a reviewer's model without changing the run state."""

from collections.abc import Callable
from dataclasses import replace

from agents import Agent
from agents.run import CallModelData, ModelInputData


def make_reviewer_filter(reviewer: Agent, tool_name: str) -> Callable[[CallModelData], ModelInputData]:
    """Omit a named function's calls and matching outputs from this agent's model requests."""
    def select(data: CallModelData) -> ModelInputData:
        original = data.model_data
        if data.agent is not reviewer:
            return original
        call_ids = {
            item["call_id"] for item in original.input
            if item.get("type") == "function_call" and item.get("name") == tool_name
        }
        if not call_ids:
            return original
        visible = [
            item for item in original.input
            if not (item.get("type") in ("function_call", "function_call_output") and item.get("call_id") in call_ids)
        ]
        return replace(original, input=visible)

    return select
