import asyncio
from dataclasses import replace

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver

from crewforge import tools
from crewforge.agents import CONTINUE_NOTE, PROGRESS_MARKER, build_agent_loop
from crewforge.config import settings
from crewforge.graph import build_app
from crewforge.team import catalog, load_role
from crewforge.tools import LOCAL_TOOLS

CONFIG = {"configurable": {"thread_id": "t1"}, "recursion_limit": 25}


def list_call(i: int) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": "list_files", "args": {}, "id": f"c{i}"}])


def test_agent_is_warned_before_tool_budget_runs_out_and_then_wraps_up(scripted):
    coder = replace(catalog().roles["coder"], max_tool_steps=3)
    factory, model = scripted({"coder": [list_call(1), list_call(2), list_call(3), AIMessage("Summary.")]})
    loop = build_agent_loop(coder, [LOCAL_TOOLS["list_files"]], factory)

    result = asyncio.run(loop.ainvoke({"messages": [HumanMessage("explore")]}))

    systems = [msgs[0].text for _, msgs in model.calls]
    assert ["left this turn" in s for s in systems] == [False, True, True, False]
    assert "2 tool step(s) left" in systems[1] and "1 tool step(s) left" in systems[2]
    # The wrap-up request is the final user message of the last call, not part of the system prompt.
    last_call = model.calls[3][1]
    assert last_call[-1].type == "human" and "budget for this turn is used up" in last_call[-1].text
    assert "budget for this turn is used up" not in systems[3]
    assert result["messages"][-1].text == "Summary."


def test_tool_steps_can_be_set_per_role(monkeypatch):
    monkeypatch.setenv("CODER_MAX_TOOL_STEPS", "25")
    assert load_role(settings.roles_dir / "coder.md").max_tool_steps == 25
    assert load_role(settings.roles_dir / "cybersec.md").max_tool_steps == settings.max_tool_steps


def test_tool_budget_is_not_capped_by_the_team_recursion_limit(scripted, monkeypatch):
    # 12 tool steps are 36+ graph steps in the agent loop, more than the team graph's limit (25).
    monkeypatch.setitem(catalog().roles, "coder", replace(catalog().roles["coder"], max_tool_steps=12))
    factory, _ = scripted({"coder": [*(list_call(i) for i in range(12)), AIMessage("Wrote nothing.")]})

    async def go():
        app = await build_app(InMemorySaver(), factory)
        await app.ainvoke({"messages": [HumanMessage("@coder explore")]}, CONFIG)
        return (await app.aget_state(CONFIG)).values

    values = asyncio.run(go())
    assert values["unfinished_agent"] == "coder" and "Wrote nothing." in values["messages"][-1].text


def _call(name: str, call_id: str, **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def test_out_of_steps_posts_progress_note_with_tool_log_and_continue_resumes(scripted, monkeypatch):
    monkeypatch.setitem(catalog().roles, "coder", replace(catalog().roles["coder"], max_tool_steps=3))
    (tools.workspace_root() / "a.py").write_text("def main(): pass\n")
    factory, model = scripted({
        "coder": [
            _call("read_file", "r1", path="a.py"),
            _call("read_file", "r2", path="missing.py"),
            _call("search_files", "s1", pattern="def main", path="."),
            AIMessage("Done: looked around.\nNext: 1) write b.py"),
            AIMessage("All done now."),
        ],
    })

    async def go():
        app = await build_app(InMemorySaver(), factory)
        await app.ainvoke({"messages": [HumanMessage("@coder build it")]}, CONFIG)
        first = (await app.aget_state(CONFIG)).values
        await app.ainvoke({"messages": [HumanMessage("continue")], "turn_count": 0}, CONFIG)
        return first, (await app.aget_state(CONFIG)).values

    first, second = asyncio.run(go())

    note = first["messages"][-1].text
    assert note.startswith(PROGRESS_MARKER)
    assert note.endswith("Tool log: Files read: a.py; Searched: 'def main' in .")
    assert first["unfinished_agent"] == "coder"
    assert first["next_agent"] == "FINISH" and "ran out of tool steps" in first["route_reason"]

    # "continue" goes straight back to the coder, which sees its own note, the resume rule,
    # and an explicit list of files it already read.
    resumed_input = [msgs for agent, msgs in model.calls if agent == "coder"][-1]
    assert CONTINUE_NOTE.strip() in resumed_input[0].text
    assert resumed_input[-2].type == "ai" and resumed_input[-2].text.startswith(PROGRESS_MARKER)
    assert resumed_input[-1].text.startswith("[USER]:\ncontinue")
    assert "You already read: a.py. Do not read these again" in resumed_input[-1].text
    assert second["messages"][-1].text == "All done now."
    assert second["unfinished_agent"] == ""
