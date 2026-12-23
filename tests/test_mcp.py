from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool

from crewforge import approvals, graph
from crewforge.approvals import approval_requests, refusal


def _mcp_tool(name: str, **annotations):
    return StructuredTool.from_function(
        lambda **kw: "ok", name=name, description=name, metadata=annotations or None
    )


def test_mcp_write_tools_need_approval_and_can_be_removed(isolated_settings, monkeypatch):

    tools = [
        _mcp_tool("git_status"), _mcp_tool("git_log"), _mcp_tool("git_commit"), _mcp_tool("git_push"),
        _mcp_tool("frobnicate"), _mcp_tool("create_pull_request", readOnlyHint=False),
        _mcp_tool("pull_request_read", readOnlyHint=True), _mcp_tool("get_things", destructiveHint=True),
    ]
    monkeypatch.setattr(approvals, "MCP_WRITE_TOOLS", {})
    monkeypatch.setattr(graph, "MCP_WRITE_TOOLS", approvals.MCP_WRITE_TOOLS)
    approvals.register_mcp_tools({"git": tools})
    assert sorted(approvals.MCP_WRITE_TOOLS) == [
        "create_pull_request", "frobnicate", "get_things", "git_commit", "git_push",
    ]

    commit = {"name": "git_commit", "args": {"message": "feat: add overlays"}, "id": "m1"}
    status = {"name": "git_status", "args": {}, "id": "m2"}
    history = [AIMessage("", tool_calls=[commit, status])]
    [request] = approval_requests(history)
    assert request == {
        "id": "m1", "type": "mcp_write_approval", "detail": "git: git_commit(message='feat: add overlays')",
    }
    assert "denied this write action" in refusal(commit, history, {})
    assert refusal(commit, history, {"m1": True}) is None and refusal(status, history, {}) is None

    monkeypatch.setattr(isolated_settings, "mcp_writes", "off")
    names = [t.name for t in graph.tools_for_agent("release_manager", {"git": tools})]
    assert "git_status" in names and "pull_request_read" in names and "git_commit" not in names
