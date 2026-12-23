import asyncio

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from crewforge import tools
from crewforge.cli import ChatSession
from crewforge.graph import build_app

CONFIG = {"configurable": {"thread_id": "t1"}, "recursion_limit": 25}


def tool_call(name: str, call_id: str = "call-1", **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def test_full_cycle_keeps_tool_traffic_private(scripted, isolated_settings):
    factory, model = scripted({
        "coder": [
            tool_call("write_file", path="hello.py", content="print('hi')\n"),
            AIMessage("Wrote hello.py"),
        ],
        "code_reviewer": [AIMessage("Good.\nOUTCOME: PASS")],
        "cybersec": [AIMessage("Safe.\n**OUTCOME: PASS**")],
    })

    async def go():
        app = await build_app(InMemorySaver(), factory)
        await app.ainvoke({"messages": [HumanMessage("@coder add hello.py")]}, CONFIG)
        return (await app.aget_state(CONFIG)).values

    state = asyncio.run(go())

    assert (isolated_settings.workspace_dir / "hello.py").read_text() == "print('hi')\n"
    assert [(m.type, m.name) for m in state["messages"]] == [
        ("human", None), ("ai", "coder"), ("ai", "code_reviewer"), ("ai", "cybersec"),
    ]
    assert not any(isinstance(m, ToolMessage) or getattr(m, "tool_calls", None) for m in state["messages"])
    assert state["next_agent"] == "FINISH"

    # The reviewer sees the coder's reply as a labeled user message, not as its own.
    reviewer_input = next(msgs for agent, msgs in model.calls if agent == "code_reviewer")
    assert reviewer_input[-1].type == "human"
    assert "[CODER]:\nWrote hello.py" in reviewer_input[-1].text
    # Its outcome lines are generated from the team flow.
    assert "- OUTCOME: PASS if the code is good to go (goes to cybersec)." in reviewer_input[0].text
    assert state["team"] == "app" and "cybersec" in state["roster"]


def test_designer_architect_loop_then_hand_off_to_coder(scripted):
    factory, model = scripted({
        "designer": [
            AIMessage("Todo spec.\nOUTCOME: SPEC_READY"),
            AIMessage("Use SQLite.\nOUTCOME: SPEC_READY"),
        ],
        "system_architect": [
            AIMessage("Which storage?\nOUTCOME: QUESTIONS"),
            AIMessage("Design done.\nOUTCOME: READY"),
        ],
        "coder": [AIMessage("Nothing to write yet.")],
    })

    async def go():
        app = await build_app(InMemorySaver(), factory)
        await app.ainvoke({"messages": [HumanMessage("@designer todo app")], "loop_counts": {}}, CONFIG)
        return (await app.aget_state(CONFIG)).values

    state = asyncio.run(go())

    assert [m.name for m in state["messages"][1:]] == [
        "designer", "system_architect", "designer", "system_architect", "coder",
    ]
    assert state["loop_counts"] == {"design": 1}
    # The designer sees the architect's questions when it is called back.
    second_designer_input = [msgs for agent, msgs in model.calls if agent == "designer"][1]
    assert "[SYSTEM_ARCHITECT]:\nWhich storage?" in second_designer_input[-1].text


def _fake_podman(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class Proc:
        returncode = 0

        async def communicate(self):
            return b"installed", b""

    async def fake_exec(*cmd, **kwargs):
        calls.append(list(cmd))
        return Proc()

    monkeypatch.setattr(tools.asyncio, "create_subprocess_exec", fake_exec)
    return calls


def _network_scripts():
    return {
        "coder": [
            tool_call("run_in_podman", command="pip install requests", network=True),
            AIMessage("Done."),
        ],
    }


def test_network_request_pauses_for_approval_and_can_be_denied(scripted, monkeypatch):
    podman_calls = _fake_podman(monkeypatch)
    factory, model = scripted(_network_scripts())

    async def go():
        app = await build_app(InMemorySaver(), factory)
        await app.ainvoke({"messages": [HumanMessage("@coder install requests")]}, CONFIG)
        snapshot = await app.aget_state(CONFIG)
        [pending] = snapshot.interrupts
        assert [r["detail"] for r in pending.value["requests"]] == ["pip install requests"]
        await app.ainvoke(Command(resume={pending.id: {"call-1": False}}), CONFIG)
        return (await app.aget_state(CONFIG)).values

    state = asyncio.run(go())

    assert podman_calls == []
    coder_calls = [msgs for agent, msgs in model.calls if agent == "coder"]
    tool_result = coder_calls[-1][-1]
    assert isinstance(tool_result, ToolMessage) and "denied" in tool_result.text
    assert state["messages"][-1].text == "Done."


def test_cli_session_streams_tool_calls_and_resumes_approved_network(scripted, monkeypatch, capsys):
    podman_calls = _fake_podman(monkeypatch)
    factory, _ = scripted(_network_scripts())

    async def go():
        session = await ChatSession.open("t1", llm_factory=factory)
        try:
            interrupts = await session.send("@coder install requests")
            assert len(interrupts) == 1
            assert await session.resume({interrupts[0].id: {"call-1": True}}) == []
        finally:
            await session.close()

    asyncio.run(go())

    assert len(podman_calls) == 1 and "--network=none" not in podman_calls[0]
    out = capsys.readouterr().out
    assert "coder → run_in_podman(pip install requests) [network]" in out
    assert "[CODER]:\nDone." in out
