from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from crewforge.context import CONTINUE_PROMPT, render_for_agent


def test_render_labels_speakers_drops_tool_traffic_and_merges_roles():
    history = [
        HumanMessage("build it"),
        AIMessage("design", name="system_architect"),
        AIMessage("", name="coder", tool_calls=[{"name": "write_file", "args": {}, "id": "x"}]),
        ToolMessage("Wrote 3 chars", tool_call_id="x"),
        AIMessage("code done", name="coder"),
        AIMessage("VERDICT: FIX_CODER", name="code_reviewer"),
    ]

    rendered = render_for_agent(history, "coder", max_tokens=10_000)

    assert [(m.type, m.text) for m in rendered] == [
        ("human", "[USER]:\nbuild it\n\n[SYSTEM_ARCHITECT]:\ndesign"),
        ("ai", "code done"),
        ("human", "[CODE_REVIEWER]:\nVERDICT: FIX_CODER"),
    ]
    assert not any(getattr(m, "tool_calls", None) for m in rendered)


def test_render_always_ends_with_human_message():
    rendered = render_for_agent([HumanMessage("hi"), AIMessage("hello", name="coder")], "coder", 10_000)
    assert rendered[-1].text == CONTINUE_PROMPT


def test_render_trims_old_history_but_keeps_latest():
    history = []
    for i in range(50):
        history += [HumanMessage(f"request {i} " + "x" * 400), AIMessage(f"reply {i}", name="coder")]
    history.append(HumanMessage("latest"))

    rendered = render_for_agent(history, "coder", max_tokens=1_000)

    assert len(rendered) < 20
    assert rendered[0].type == "human"
    assert rendered[-1].text == "[USER]:\nlatest"


def test_render_truncates_single_oversized_message():
    rendered = render_for_agent([HumanMessage("y" * 50_000 + "END")], "coder", max_tokens=100)
    assert len(rendered) == 1 and rendered[0].text.endswith("END") and len(rendered[0].text) < 1_000
