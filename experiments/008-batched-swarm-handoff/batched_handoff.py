"""Route a LangChain agent after its current tool batch finishes."""

from collections.abc import Mapping
from typing import Annotated, NotRequired

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.messages import AIMessage, ToolMessage
from langchain.tools import BaseTool, InjectedToolCallId, tool
from langgraph.graph import END, StateGraph
from langgraph.types import Command
from langgraph_swarm import SwarmState


class RoutingState(AgentState):
    active_agent: NotRequired[str | None]


class AmbiguousHandoff(ValueError):
    """A model turn requested more than one handoff."""


def _handoff_tool(name: str, destination: str) -> BaseTool:
    @tool(name, description=f"Transfer the conversation to {destination}.")
    def transfer(tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
        reply = ToolMessage(name=name, tool_call_id=tool_call_id, content=f"Transferred to {destination}")
        return Command(update={"messages": [reply], "active_agent": destination})

    return transfer


class BatchHandoff(AgentMiddleware):
    """Register named handoff tools on one sender and route its completed state."""

    state_schema = RoutingState

    def __init__(self, source: str, destinations: Mapping[str, str]):
        if source in destinations.values():
            raise ValueError(f"A handoff from {source!r} needs another agent as its destination")
        self.source = source
        self._destinations = dict(destinations)
        self.tools = [_handoff_tool(name, dest) for name, dest in self._destinations.items()]

    def after_model(self, state: RoutingState, runtime) -> None:
        message = state["messages"][-1]
        if isinstance(message, AIMessage):
            handoffs = [call["name"] for call in message.tool_calls if call["name"] in self._destinations]
            if len(handoffs) > 1:
                raise AmbiguousHandoff(f"Choose one handoff per turn. Received {handoffs!r}")

    @hook_config(can_jump_to=["end"])
    def before_model(self, state: RoutingState, runtime) -> dict | None:
        if state.get("active_agent") not in (None, self.source):
            return {"jump_to": "end"}
        return None

    def add_routes(self, builder: StateGraph) -> None:
        """Call once on the swarm builder before compiling it."""

        def next_agent(state: SwarmState) -> str:
            active = state.get("active_agent")
            return active if active is not None and active != self.source else END

        builder.add_conditional_edges(self.source, next_agent, [END, *sorted(set(self._destinations.values()))])
