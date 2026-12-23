"""Host-side policy for tools that reach the internet: sandbox network and web search.

Approvals are collected in one step *before* the tools run, so a resumed graph never
re-executes a tool that already ran (LangGraph re-runs the whole interrupted node on resume).
"""

from collections.abc import Sequence

from langchain_core.messages import AIMessage, AnyMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest

from .config import settings

NETWORK_DENIED = (
    "Error: network access was denied by the host. "
    "Run the command without network, or ask the user to install dependencies."
)
SEARCH_DENIED = "Error: the user denied this web search. Continue without it or ask the user."


def _search_limit_reached() -> str:
    return (
        f"Error: web search limit reached ({settings.web_search_max_per_turn} per turn). "
        "Continue with what you have, or list the open questions in your reply."
    )


def _mode(call: dict) -> str | None:
    """off/ask/on for calls that need the host's permission, else None."""
    if call["name"] == "web_search":
        return settings.web_search
    if call["name"] == "run_in_podman" and call.get("args", {}).get("network"):
        return settings.sandbox_network
    return None


def search_position(messages: Sequence[AnyMessage], call_id: str) -> int:
    """0-based index of a web_search call among all web_search calls in this agent turn."""
    ids = [
        call["id"]
        for m in messages
        if isinstance(m, AIMessage)
        for call in m.tool_calls
        if call["name"] == "web_search"
    ]
    return ids.index(call_id) if call_id in ids else len(ids)


def _over_search_limit(messages: Sequence[AnyMessage], call: dict) -> bool:
    return call["name"] == "web_search" and (
        search_position(messages, call["id"]) >= settings.web_search_max_per_turn
    )


def approval_requests(messages: Sequence[AnyMessage]) -> list[dict]:
    """Requests the user must answer for the tool calls in the latest model message."""
    last = messages[-1] if messages else None
    if not isinstance(last, AIMessage):
        return []
    requests = []
    for call in last.tool_calls:
        if _mode(call) != "ask" or _over_search_limit(messages, call):
            continue
        if call["name"] == "web_search":
            kind, detail = "web_search_approval", call["args"].get("query")
        else:
            kind, detail = "network_approval", call["args"].get("command")
        requests.append({"id": call["id"], "type": kind, "detail": detail})
    return requests


def refusal(call: dict, messages: Sequence[AnyMessage], approvals: dict[str, bool]) -> str | None:
    """Error text if this call must not run, else None."""
    mode = _mode(call)
    if mode is None:
        return None
    if _over_search_limit(messages, call):
        return _search_limit_reached()
    allowed = mode == "on" or (mode == "ask" and approvals.get(call["id"]) is True)
    if allowed:
        return None
    return SEARCH_DENIED if call["name"] == "web_search" else NETWORK_DENIED


async def enforce(request: ToolCallRequest, execute):
    """ToolNode wrapper: refuse calls the host did not allow, run the rest."""
    state = request.state if isinstance(request.state, dict) else {}
    reason = refusal(request.tool_call, state.get("messages", []), state.get("approvals") or {})
    if reason:
        return ToolMessage(
            content=reason,
            name=request.tool_call["name"],
            tool_call_id=request.tool_call["id"],
            status="error",
        )
    return await execute(request)
