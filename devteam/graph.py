"""Assemble the team graph."""

import logging

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy

from .agents import build_agent_node
from .config import AGENTS, FINISH, MCP_SERVERS, settings
from .llm import LLMFactory, make_openrouter_llm
from .state import TeamState
from .supervisor import build_supervisor_node
from .tools import LOCAL_TOOLS

log = logging.getLogger(__name__)


async def load_mcp_tools(servers: dict[str, dict]) -> dict[str, list[BaseTool]]:
    if not servers:
        return {}
    client = MultiServerMCPClient(servers)
    tools_by_server: dict[str, list[BaseTool]] = {}
    for name in servers:
        try:
            tools_by_server[name] = await client.get_tools(server_name=name)
            log.info("Loaded %d tools from MCP '%s'", len(tools_by_server[name]), name)
        except Exception as exc:
            log.warning("Could not connect to MCP '%s': %s", name, exc)
            tools_by_server[name] = []
    return tools_by_server


def tools_for_agent(name: str, tools_by_server: dict[str, list[BaseTool]]) -> list[BaseTool]:
    config = AGENTS[name]
    tools: list[BaseTool] = []
    for server in config.mcp_servers:
        if server not in MCP_SERVERS:
            log.warning("Agent '%s' uses MCP server '%s', which is not configured.", name, server)
        tools.extend(tools_by_server.get(server, []))
    tools.extend(
        LOCAL_TOOLS[t]
        for t in config.local_tools
        if not (t == "web_search" and settings.web_search == "off")
    )
    return tools


async def build_app(checkpointer, llm_factory: LLMFactory = make_openrouter_llm):
    tools_by_server = await load_mcp_tools(MCP_SERVERS)

    builder = StateGraph(TeamState)
    # Only the side-effect-free supervisor is retried by the graph; agents run tools
    # (file writes, sandbox commands) that must not be replayed blindly.
    builder.add_node(
        "supervisor",
        build_supervisor_node(llm_factory),
        retry_policy=RetryPolicy(max_attempts=2, initial_interval=1.0),
    )
    builder.add_edge(START, "supervisor")

    for name, config in AGENTS.items():
        builder.add_node(name, build_agent_node(config, tools_for_agent(name, tools_by_server), llm_factory))
        builder.add_edge(name, "supervisor")

    builder.add_conditional_edges(
        "supervisor",
        lambda state: state["next_agent"],
        {**{name: name for name in AGENTS}, FINISH: END},
    )
    return builder.compile(checkpointer=checkpointer)
