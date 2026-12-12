"""Expose a fresh smolagents worker for each tool call."""

from collections.abc import Callable
from typing import ClassVar

from smolagents import Tool, ToolCallingAgent


class IsolatedDelegate(Tool):
    """Run each delegation on the agent returned by a caller-supplied factory."""

    inputs: ClassVar[dict[str, dict[str, str | bool | type]]] = {
        "task": {"type": "string", "description": "The task for the delegated agent."},
        "additional_args": {
            "type": "object",
            "description": "Extra named inputs for this run.",
            "nullable": True,
        },
    }
    output_type = "string"

    def __init__(
        self, name: str, description: str, make_agent: Callable[[], ToolCallingAgent]
    ):
        self.name = name
        self.description = description
        self.make_agent = make_agent
        super().__init__()

    def forward(self, task: str, additional_args: dict | None = None) -> str:
        agent = self.make_agent()
        return agent(task=task, additional_args=additional_args)
