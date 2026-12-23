import operator
from typing import Annotated, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class TeamState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    team: str  # team preset name (teams/<team>.yaml)
    roster: list[str]  # active roles of this session; the preset's `roles` until hired/fired
    next_agent: str
    route_reason: str
    route_loop: str  # e.g. "revision 2/3" when the last route counted a loop round
    last_agent: str
    wrote_files: bool
    unfinished_agent: str  # agent whose last turn ran out of tool steps, else ""
    turn_count: int
    loop_counts: dict[str, int]  # rounds per flow loop in the current user message


class AgentLoopState(TypedDict, total=False):
    """Private state of one agent turn; tool chatter never reaches TeamState."""

    messages: Annotated[list[AnyMessage], add_messages]
    instructions: str  # outcome lines for this turn, generated from the team flow
    approvals: Annotated[dict[str, bool], operator.or_]  # tool_call_id -> allowed by the user
