"""Host-side policy for tools that reach the internet, cost money or change external systems: sandbox
network, web search, image generation, external agent consultations, remote deploy commands and MCP
write actions, plus per-turn call limits.

Approvals are collected in one step *before* the tools run, so a resumed graph never
re-executes a tool that already ran (LangGraph re-runs the whole interrupted node on resume).
"""

import re
from collections.abc import Sequence

from langchain_core.messages import AIMessage, AnyMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest

from .config import settings
from .remote import REMOTE_TOOLS, describe_call, precheck

NETWORK_DENIED = (
    "Error: network access was denied by the host. "
    "Run the command without network, or ask the user to install dependencies."
)
SEARCH_DENIED = "Error: the user denied this web search. Continue without it or ask the user."
IMAGE_DENIED = (
    "Error: the user denied this image generation. Continue without it (e.g. placeholder art made "
    "with Pillow), or ask the user."
)
MCP_DENIED = (
    "Error: the user denied this write action. Stop and list the remaining steps for the user, "
    "or ask the user."
)
EXTERNAL_DENIED = "Error: the user denied this external consultation. Continue without it, or ask the user."
REMOTE_DENIED = (
    "Error: the user denied this remote action. Stop and tell the user what you wanted to run and why, "
    "or ask the user."
)
DENIED = {
    "web_search": SEARCH_DENIED,
    "generate_image": IMAGE_DENIED,
    "consult_external": EXTERNAL_DENIED,
    **dict.fromkeys(REMOTE_TOOLS, REMOTE_DENIED),
}
# MCP tool name -> server, for tools that may change something (not marked read-only).
MCP_WRITE_TOOLS: dict[str, str] = {}
READ_WORDS = {"get", "list", "search", "read", "view", "find", "describe", "show", "status", "log", "diff"}
WRITE_WORDS = {
    "add", "apply", "checkout", "commit", "create", "delete", "edit", "exec", "merge", "move", "push",
    "rebase", "remove", "rename", "reset", "revert", "run", "set", "tag", "update", "write",
}


def is_read_only(tool) -> bool:
    """MCP's readOnlyHint decides. Without annotations, a tool is read-only only if its name has a
    read word (git_status, list_issues) and no write word; unknown tools count as writes."""
    meta = tool.metadata or {}
    if meta.get("readOnlyHint") is not None:
        return bool(meta["readOnlyHint"])
    if meta.get("destructiveHint"):
        return False
    words = set(re.split(r"[^a-z]+", tool.name.lower()))
    return bool(words & READ_WORDS) and not words & WRITE_WORDS


def register_mcp_tools(tools_by_server: dict) -> None:
    MCP_WRITE_TOOLS.clear()
    for server, tools in tools_by_server.items():
        MCP_WRITE_TOOLS.update({t.name: server for t in tools if not is_read_only(t)})


LIMIT_LABELS = {
    "web_search": "web search",
    "generate_image": "image generation",
    "view_image": "view_image",
    "consult_external": "external consultation",
    "remote_exec": "remote command",
}


def _turn_limit(name: str) -> int | None:
    return {
        "web_search": settings.web_search_max_per_turn,
        "generate_image": settings.image_gen_max_per_turn,
        "view_image": settings.view_image_max_per_turn,
        "consult_external": settings.external_agent_max_per_turn,
        "remote_exec": settings.remote_exec_max_per_turn,
    }.get(name)


def _limit_reached(name: str) -> str:
    return (
        f"Error: {LIMIT_LABELS[name]} limit reached ({_turn_limit(name)} per turn). "
        "Continue with what you have, or list the open questions in your reply."
    )


def _mode(call: dict) -> str | None:
    """off/ask/on for calls that need the host's permission, else None."""
    if call["name"] == "web_search":
        return settings.web_search
    if call["name"] == "generate_image":
        return settings.image_gen
    if call["name"] == "consult_external":
        return settings.external_agent
    if call["name"] in REMOTE_TOOLS:
        # Calls the tool rejects anyway (unknown target, secret-printing command) run without asking.
        return None if precheck(call) else settings.remote_exec
    if call["name"] in MCP_WRITE_TOOLS:
        return settings.mcp_writes
    if call["name"] == "run_in_podman" and call.get("args", {}).get("network"):
        return settings.sandbox_network
    return None


def call_position(messages: Sequence[AnyMessage], call: dict) -> int:
    """0-based index of a call among all calls of the same tool in this agent turn."""
    ids = [
        c["id"]
        for m in messages
        if isinstance(m, AIMessage)
        for c in m.tool_calls
        if c["name"] == call["name"]
    ]
    return ids.index(call["id"]) if call["id"] in ids else len(ids)


def _over_limit(messages: Sequence[AnyMessage], call: dict) -> bool:
    limit = _turn_limit(call["name"])
    return limit is not None and call_position(messages, call) >= limit


def _approval(call: dict) -> tuple[str, str]:
    args = call.get("args") or {}
    if call["name"] == "web_search":
        return "web_search_approval", args.get("query")
    if call["name"] == "generate_image":
        refs = args.get("references") or []
        edit = f" (editing {', '.join(refs)})" if refs else ""
        return "image_approval", f"{args.get('path')}{edit} with {settings.image_model}: {args.get('prompt')}"
    if call["name"] == "consult_external":
        command = settings.external_agent_cmd.split(maxsplit=1)[0] if settings.external_agent_cmd else "?"
        return "external_agent_approval", f"{command}: {args.get('prompt')}"
    if call["name"] in REMOTE_TOOLS:
        return "remote_approval", describe_call(call)
    if call["name"] in MCP_WRITE_TOOLS:
        detail = ", ".join(f"{k}={v!r}" for k, v in args.items())
        return "mcp_write_approval", f"{MCP_WRITE_TOOLS[call['name']]}: {call['name']}({detail})"
    profile = args.get("profile")
    return "network_approval", f"[{profile}] {args.get('command')}" if profile else args.get("command")


def approval_requests(messages: Sequence[AnyMessage]) -> list[dict]:
    """Requests the user must answer for the tool calls in the latest model message."""
    last = messages[-1] if messages else None
    if not isinstance(last, AIMessage):
        return []
    requests = []
    for call in last.tool_calls:
        if _mode(call) != "ask" or _over_limit(messages, call):
            continue
        kind, detail = _approval(call)
        requests.append({"id": call["id"], "type": kind, "detail": detail})
    return requests


def refusal(call: dict, messages: Sequence[AnyMessage], approvals: dict[str, bool]) -> str | None:
    """Error text if this call must not run, else None."""
    if _over_limit(messages, call):
        return _limit_reached(call["name"])
    mode = _mode(call)
    if mode is None:
        return None
    allowed = mode == "on" or (mode == "ask" and approvals.get(call["id"]) is True)
    if allowed:
        return None
    if call["name"] in MCP_WRITE_TOOLS:
        return MCP_DENIED
    return DENIED.get(call["name"], NETWORK_DENIED)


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
