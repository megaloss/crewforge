import pytest
from langchain_core.messages import AIMessage, HumanMessage

from devteam.config import AGENTS
from devteam.supervisor import deterministic_route, extract_verdict, mentioned_agent, supervisor_prompt


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Echoed instructions must not win over the final verdict line.
        ("Output one of:\nVERDICT: PASS\nVERDICT: FIX_CODER\n\nBug found.\nVERDICT: FIX_CODER", "FIX_CODER"),
        ("All good.\n**VERDICT: pass**", "PASS"),
        ("> VERDICT: FIX_ARCH", "FIX_ARCH"),
        ("The VERDICT: PASS is not on its own line", None),
        ("no verdict", None),
    ],
)
def test_extract_verdict(text, expected):
    assert extract_verdict(text) == expected


def test_mentions_resolve_aliases_and_ignore_unknown():
    assert mentioned_agent("@reviewer check it") == "code_reviewer"
    assert mentioned_agent("@design a todo app") == "designer"
    assert mentioned_agent("@Coder fix") == "coder"
    assert mentioned_agent("@nobody hi") is None
    assert mentioned_agent("email me@coder") is None


def after(agent: str, text: str, **state) -> dict:
    return {"messages": [HumanMessage("do it"), AIMessage(text, name=agent)], "last_agent": agent, **state}


@pytest.mark.parametrize(
    ("state", "target", "revision"),
    [
        ({"messages": [HumanMessage("build a todo app")]}, None, None),
        ({"messages": [HumanMessage("@security audit")]}, "cybersec", None),
        (after("system_architect", "Design...\nHANDOFF: CODER"), "coder", None),
        (after("system_architect", "Use Postgres, it fits."), "FINISH", None),
        (after("coder", "done", wrote_files=True), "code_reviewer", None),
        (after("coder", "No change needed.", wrote_files=False), "FINISH", None),
        (after("code_reviewer", "VERDICT: PASS"), "cybersec", None),
        (after("code_reviewer", "hmm"), "cybersec", None),
        (after("code_reviewer", "VERDICT: FIX_CODER", revision_count=1), "coder", 2),
        (after("cybersec", "VERDICT: FIX_ARCH"), "system_architect", 1),
        (after("cybersec", "VERDICT: FIX_CODER", revision_count=3), "FINISH", None),
        (after("cybersec", "VERDICT: PASS"), "FINISH", None),
        (after("coder", "done", wrote_files=True, turn_count=12), "FINISH", None),
        ({"messages": [HumanMessage("@coder hi")], "turn_count": 12}, "FINISH", None),
    ],
)
def test_deterministic_route(state, target, revision):
    route = deterministic_route(state)
    if target is None:
        assert route is None
        return
    assert route.next_agent == target
    assert route.revision_count == revision


@pytest.mark.parametrize(
    ("state", "target", "rounds"),
    [
        (after("designer", "Spec...\nHANDOFF: ARCHITECT"), "system_architect", None),
        (after("designer", "1. Need login? 2. Mobile?"), "FINISH", None),
        (after("system_architect", "Q: which DB?\n**HANDOFF: DESIGNER**"), "designer", 1),
        (after("system_architect", "Too complex.\nHANDOFF: DESIGNER", design_rounds=1), "designer", 2),
        (after("system_architect", "Still unclear.\nHANDOFF: DESIGNER", design_rounds=2), "FINISH", None),
        # Echoed instructions: the last handoff line wins.
        (after("system_architect", "HANDOFF: CODER\nHANDOFF: DESIGNER\nQ?\nHANDOFF: DESIGNER"),
         "designer", 1),
    ],
)
def test_design_loop_routes(state, target, rounds):
    route = deterministic_route(state)
    assert route.next_agent == target
    assert route.design_rounds == rounds


def test_architect_questions_go_to_user_without_designer(monkeypatch):
    monkeypatch.delitem(AGENTS, "designer")
    route = deterministic_route(after("system_architect", "Which DB?\nHANDOFF: DESIGNER"))
    assert route.next_agent == "FINISH"
    assert "you" in route.reason
    assert "For a new app or feature idea, pick system_architect." in supervisor_prompt()
    assert "- designer:" not in supervisor_prompt()


def test_supervisor_prompt_sends_new_ideas_to_designer():
    prompt = supervisor_prompt()
    assert "- designer:" in prompt
    assert "For a new app or feature idea, pick designer." in prompt


@pytest.mark.parametrize(
    ("state", "target"),
    [
        # Unfinished work is never passed down the pipeline, even if files were written.
        (after("coder", "PROGRESS (incomplete)", wrote_files=True, unfinished_agent="coder"), "FINISH"),
        (after("code_reviewer", "VERDICT: PASS", unfinished_agent="code_reviewer"), "FINISH"),
        # A normally finished turn continues the pipeline.
        (after("coder", "done", wrote_files=True, unfinished_agent=""), "code_reviewer"),
        ({"messages": [HumanMessage("continue, skip the frontend")], "unfinished_agent": "coder"}, "coder"),
        ({"messages": [HumanMessage("Go on")], "unfinished_agent": "cybersec"}, "cybersec"),
        ({"messages": [HumanMessage("@reviewer look")], "unfinished_agent": "coder"}, "code_reviewer"),
        ({"messages": [HumanMessage("continue")], "unfinished_agent": ""}, None),
        ({"messages": [HumanMessage("continuous deployment idea")], "unfinished_agent": "coder"}, None),
    ],
)
def test_unfinished_work_routing(state, target):
    route = deterministic_route(state)
    assert (route.next_agent if route else None) == target
