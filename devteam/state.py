import operator
from typing import Annotated, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class TeamState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    next_agent: str
    route_reason: str
    last_agent: str
    wrote_files: bool
    unfinished_agent: str  # agent whose last turn ran out of tool steps, else ""
    turn_count: int
    revision_count: int
    design_rounds: int


class AgentLoopState(TypedDict, total=False):
    """Private state of one agent turn; tool chatter never reaches TeamState."""

    messages: Annotated[list[AnyMessage], add_messages]
    approvals: Annotated[dict[str, bool], operator.or_]  # tool_call_id -> allowed by the user
