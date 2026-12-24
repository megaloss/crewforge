"""Agent nodes: each runs a private model <-> tools loop and publishes one reply."""

import re
from collections.abc import Sequence

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import interrupt

from .approvals import approval_requests, enforce
from .config import settings
from .context import render_for_agent
from .images import with_images
from .llm import LLMFactory
from .state import AgentLoopState, TeamState
from .team import AgentConfig, active_roster, current_team, team_instructions

PROGRESS_MARKER = "PROGRESS (incomplete)"

TOOL_BUDGET_REQUEST = (
    "[SUPERVISOR]: Your tool budget for this turn is used up. Do not call tools. "
    "Reply ONLY with a progress note so the work can be continued later, in exactly this format:\n"
    f"{PROGRESS_MARKER}\n"
    "Done: what is finished.\n"
    "Findings: key facts with file:line, so they do not need to be looked up again.\n"
    "Changed: files you wrote and what changed (or 'none').\n"
    "Next: numbered remaining steps."
)
LOW_BUDGET_NOTE = (
    "\n\nOnly {left} tool step(s) left this turn. Put all remaining tool calls into as few steps "
    "as possible and finish the most important part first."
)
CONTINUE_NOTE = (
    f"\n\nIf your own latest message in the chat starts with '{PROGRESS_MARKER}', you ran out of tool "
    "steps last time: continue from its Next list. Trust its Findings and tool log; do not re-read or "
    "re-search files listed there unless you need their exact current content to edit them."
)
LOW_BUDGET_STEPS = 2
EMPTY_REPLY = "(no reply: agent ended without a message)"


def _tool_steps(messages: Sequence) -> int:
    return sum(1 for m in messages if isinstance(m, AIMessage) and m.tool_calls)


def build_agent_loop(config: AgentConfig, tools: list[BaseTool], llm_factory: LLMFactory):
    skill = config.prompt + (CONTINUE_NOTE if tools else "")
    limit = config.max_tool_steps
    llm = llm_factory(config.model, config.temperature)
    with_tools = llm.bind_tools(tools) if tools else llm
    # Keeps tools bound (the history contains tool calls) but forbids new ones.
    wrap_up = llm.bind_tools(tools, tool_choice="none") if tools else llm

    async def call_model(state: AgentLoopState) -> dict:
        steps = _tool_steps(state["messages"])
        instructions = state.get("instructions", "")
        prompt = skill + (f"\n\n{instructions}" if instructions else "")
        # view_image pictures go in as user messages after the tool results.
        messages = with_images(state["messages"])
        if tools and steps >= limit:
            # A final user message is followed far more reliably than a system-prompt addition.
            request = HumanMessage(content=TOOL_BUDGET_REQUEST)
            response = await wrap_up.ainvoke([SystemMessage(content=prompt), *messages, request])
        else:
            left = limit - steps
            if tools and left <= LOW_BUDGET_STEPS:
                prompt += LOW_BUDGET_NOTE.format(left=left)
            response = await with_tools.ainvoke([SystemMessage(content=prompt), *messages])
        response.name = config.name
        return {"messages": [response]}

    def after_model(state: AgentLoopState) -> str:
        last = state["messages"][-1]
        if (
            isinstance(last, AIMessage)
            and last.tool_calls
            and _tool_steps(state["messages"]) <= limit
        ):
            return "approve"
        return END

    def approve(state: AgentLoopState) -> dict:
        # No side effects before interrupt(): this node is re-run from the top on resume.
        requests = approval_requests(state["messages"])
        if not requests:
            return {}
        answers = interrupt({"type": "approvals", "agent": config.name, "requests": requests})
        answers = answers if isinstance(answers, dict) else {}
        return {"approvals": {r["id"]: answers.get(r["id"]) is True for r in requests}}

    graph = StateGraph(AgentLoopState)
    graph.add_node("model", call_model)
    graph.add_edge(START, "model")
    if tools:
        graph.add_node("approve", approve)
        # handle_tool_errors=True returns exceptions to the model instead of crashing the run.
        graph.add_node("tools", ToolNode(tools, handle_tool_errors=True, awrap_tool_call=enforce))
        graph.add_conditional_edges("model", after_model, ["approve", END])
        graph.add_edge("approve", "tools")
        graph.add_edge("tools", "model")
    else:
        graph.add_edge("model", END)
    return graph.compile(name=config.name)


FILE_WRITERS = {"write_file", "generate_image"}


def wrote_files(messages: Sequence) -> bool:
    return any(
        isinstance(m, ToolMessage) and m.name in FILE_WRITERS and m.status != "error"
        and not m.text.startswith("Error:")
        for m in messages
    )


def tool_log(messages: Sequence) -> str:
    """Exact record of successful file reads, searches and writes, built from the tool calls."""
    calls = {
        call["id"]: call
        for m in messages
        if isinstance(m, AIMessage)
        for call in m.tool_calls
    }
    entries: dict[str, list[str]] = {
        "read_file": [], "search_files": [], "web_search": [], "write_file": [],
        "view_image": [], "generate_image": [], "consult_external": [], "remote_upload": [],
        "remote_exec": [],
    }
    for m in messages:
        if not isinstance(m, ToolMessage) or m.status == "error" or m.tool_call_id not in calls:
            continue
        call = calls[m.tool_call_id]
        args = call.get("args") or {}
        if call["name"] == "read_file" and not m.text.startswith("Error:"):
            start = args.get("start_line", 1)
            item = args.get("path", "?") + (f" (from line {start})" if start and start > 1 else "")
        elif call["name"] == "search_files":
            pattern = str(args.get("pattern", ""))
            pattern = pattern if len(pattern) <= 60 else pattern[:57] + "..."
            item = f"{pattern!r} in {args.get('path') or '.'}"
        elif call["name"] == "web_search" and not m.text.startswith("Error:"):
            item = repr(str(args.get("query", "")))
        elif call["name"] == "write_file":
            item = args.get("path", "?")
        elif call["name"] == "view_image" and not m.text.startswith("Error:"):
            item = ", ".join(args.get("paths") or [])
        elif call["name"] == "generate_image" and not m.text.startswith("Error:"):
            refs = args.get("references") or []
            item = args.get("path", "?") + (f" (from {', '.join(refs)})" if refs else "")
        elif call["name"] == "consult_external" and not m.text.startswith("Error:"):
            prompt = " ".join(str(args.get("prompt", "")).split())
            item = repr(prompt if len(prompt) <= 60 else prompt[:57] + "...")
        elif call["name"] in ("remote_exec", "remote_upload") and not m.text.startswith("Error:"):
            exit_code = re.match(r"EXIT CODE: (-?\d+)", m.text)
            status = f" (exit {exit_code.group(1)})" if exit_code else ""
            what = str(args.get("command", "")) if call["name"] == "remote_exec" else "workspace"
            what = what if len(what) <= 60 else what[:57] + "..."
            item = f"{args.get('target', '?')}: {what}{status}"
        else:
            continue
        if item not in entries[call["name"]]:
            entries[call["name"]].append(item)

    labels = {
        "read_file": "Files read",
        "search_files": "Searched",
        "web_search": "Web searches",
        "write_file": "Files written",
        "view_image": "Images viewed",
        "generate_image": "Images generated",
        "consult_external": "External consultations",
        "remote_upload": "Uploads",
        "remote_exec": "Remote commands",
    }
    parts = [f"{labels[name]}: {', '.join(items)}" for name, items in entries.items() if items]
    return "Tool log: " + "; ".join(parts) if parts else ""


def resume_hint(note: str) -> str:
    """Concrete instruction for an agent picking up its own PROGRESS note."""
    hint = (
        "[SUPERVISOR]: You are resuming your unfinished turn. Start at step 1 of the Next list in "
        "your PROGRESS note above."
    )
    match = re.search(r"Files read: ([^;\n]+)", note)
    if match:
        hint += (
            f" You already read: {match.group(1).strip()}. Do not read these again unless you must "
            "edit one of them; your Findings already cover them."
        )
    return hint


def build_agent_node(config: AgentConfig, tools: list[BaseTool], llm_factory: LLMFactory):
    loop = build_agent_loop(config, tools, llm_factory)
    # The loop would otherwise inherit the team graph's recursion_limit (sized for agent turns, not
    # tool steps). Each tool step is 3 graph steps (model, approve, tools), plus the final reply.
    loop_limit = {"recursion_limit": 3 * config.max_tool_steps + 10}

    async def agent_node(state: TeamState) -> dict:
        context = render_for_agent(state["messages"], config.name, settings.max_context_tokens)
        own_notes = [m for m in state["messages"] if m.type == "ai" and m.name == config.name]
        resuming = (
            state.get("unfinished_agent") == config.name
            and state["messages"][-1].type == "human"
            and own_notes
        )
        if resuming:
            context[-1] = HumanMessage(content=f"{context[-1].content}\n\n{resume_hint(own_notes[-1].text)}")
        team = current_team(state)
        instructions = team_instructions(team, config.name, active_roster(state, team))
        result = await loop.ainvoke({"messages": context, "instructions": instructions}, loop_limit)
        private = result["messages"][len(context):]
        final = next((m for m in reversed(private) if isinstance(m, AIMessage)), None)
        text = (final.text.strip() if final else "") or EMPTY_REPLY
        # Hitting the budget forces a wrap-up, so the turn counts as unfinished.
        unfinished = bool(tools) and _tool_steps(private) >= config.max_tool_steps
        if unfinished:
            if PROGRESS_MARKER not in text:
                text = f"{PROGRESS_MARKER}\n{text}"
            log = tool_log(private)
            if log:
                text += f"\n\n{log}"
        return {
            "messages": [AIMessage(content=text, name=config.name)],
            "last_agent": config.name,
            "wrote_files": wrote_files(private),
            "unfinished_agent": config.name if unfinished else "",
        }

    return agent_node
