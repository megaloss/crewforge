import pytest
from langchain_core.messages import AIMessage, HumanMessage

from crewforge.supervisor import deterministic_route, extract_outcome, mentioned_role, supervisor_prompt
from crewforge.team import catalog

APP = ["designer", "system_architect", "coder", "code_reviewer", "cybersec"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Echoed instructions must not win over the final outcome line.
        ("Output one of:\nOUTCOME: PASS\nOUTCOME: FIX_CODER\n\nBug found.\nOUTCOME: FIX_CODER", "FIX_CODER"),
        ("All good.\n**OUTCOME: pass**", "PASS"),
        ("> OUTCOME: FIX_ARCH", "FIX_ARCH"),
        ("The OUTCOME: PASS is not on its own line", None),
        ("no outcome", None),
    ],
)
def test_extract_outcome(text, expected):
    assert extract_outcome(text) == expected


def test_mentions_resolve_aliases_for_the_active_team():
    assert mentioned_role("@reviewer check it", APP) == "code_reviewer"
    assert mentioned_role("@design a todo app", APP) == "designer"
    assert mentioned_role("@Coder fix", APP) == "coder"
    # Shared aliases pick the role on the team.
    assert mentioned_role("@architect netcode?", catalog().teams["game"].roles) == "game_architect"
    assert mentioned_role("@nobody hi", APP) is None
    assert mentioned_role("email me@coder", APP) is None


def after(agent: str, text: str, **state) -> dict:
    return {"messages": [HumanMessage("do it"), AIMessage(text, name=agent)], "last_agent": agent, **state}


@pytest.mark.parametrize(
    ("state", "target", "loops"),
    [
        ({"messages": [HumanMessage("build a todo app")]}, None, None),
        ({"messages": [HumanMessage("@security audit")]}, "cybersec", None),
        (after("system_architect", "Design...\nOUTCOME: READY"), "coder", None),
        (after("system_architect", "Use Postgres, it fits."), "FINISH", None),
        (after("coder", "done", wrote_files=True), "code_reviewer", None),
        (after("coder", "No change needed.", wrote_files=False), "FINISH", None),
        (after("code_reviewer", "OUTCOME: PASS"), "cybersec", None),
        (after("code_reviewer", "hmm"), "cybersec", None),
        (after("code_reviewer", "OUTCOME: FIX_CODER", loop_counts={"revision": 1}), "coder", "revision"),
        (after("cybersec", "OUTCOME: FIX_ARCH"), "system_architect", "revision"),
        (after("cybersec", "OUTCOME: FIX_CODER", loop_counts={"revision": 3}), "FINISH", None),
        (after("cybersec", "OUTCOME: PASS"), "FINISH", None),
        (after("coder", "done", wrote_files=True, turn_count=12), "FINISH", None),
        ({"messages": [HumanMessage("@coder hi")], "turn_count": 12}, "FINISH", None),
    ],
)
def test_app_flow_routes(state, target, loops):
    route = deterministic_route(state)
    if target is None:
        assert route is None
        return
    assert route.next_agent == target
    assert route.loop == loops


@pytest.mark.parametrize(
    ("state", "target", "loop"),
    [
        (after("designer", "Spec...\nOUTCOME: SPEC_READY"), "system_architect", None),
        (after("designer", "1. Need login? 2. Mobile?"), "FINISH", None),
        (after("system_architect", "Q: which DB?\n**OUTCOME: QUESTIONS**"), "designer", "design"),
        (after("system_architect", "Too complex.\nOUTCOME: QUESTIONS", loop_counts={"design": 1}),
         "designer", "design"),
        (after("system_architect", "Still unclear.\nOUTCOME: QUESTIONS", loop_counts={"design": 2}),
         "FINISH", None),
        # Echoed instructions: the last outcome line wins.
        (after("system_architect", "OUTCOME: READY\nOUTCOME: QUESTIONS\nQ?\nOUTCOME: QUESTIONS"),
         "designer", "design"),
    ],
)
def test_design_loop_routes(state, target, loop):
    route = deterministic_route(state)
    assert route.next_agent == target
    assert route.loop == loop


def test_loop_limit_can_be_overridden_from_env(monkeypatch):
    monkeypatch.setenv("MAX_REVISION_ROUNDS", "5")
    route = deterministic_route(after("cybersec", "OUTCOME: FIX_CODER", loop_counts={"revision": 3}))
    assert route.next_agent == "coder"
    assert "revision 4/5" in route.reason


def test_fired_roles_are_skipped_by_fallbacks_and_prompts():
    roster = [r for r in APP if r not in {"designer", "cybersec"}]
    route = deterministic_route(after("system_architect", "Which DB?\nOUTCOME: QUESTIONS", roster=roster))
    assert route.next_agent == "FINISH" and "you" in route.reason
    assert deterministic_route(after("code_reviewer", "OUTCOME: PASS", roster=roster)).next_agent == "FINISH"

    prompt = supervisor_prompt(catalog().teams["app"], roster)
    assert "For a new idea or feature request, pick system_architect." in prompt
    assert "- designer:" not in prompt and "- cybersec:" not in prompt


def test_supervisor_prompt_uses_team_purpose_entry_and_hints():
    game = catalog().teams["game"]
    prompt = supervisor_prompt(game, game.roles)
    assert "You coordinate a game-dev team building an online multiplayer game" in prompt
    assert "For a new idea or feature request, pick game_designer." in prompt
    assert "- To test or playtest the current build, pick playtester." in prompt
    assert "devops" not in prompt  # optional role, not hired


def test_mentioning_a_role_off_the_team_asks_to_hire_it():
    route = deterministic_route({"messages": [HumanMessage("@devops ship it")]})
    assert route.next_agent == "FINISH" and "/hire devops" in route.reason


def test_hired_role_without_flow_answers_then_hands_back():
    state = after("playtester", "Looks fine.\nOUTCOME: PASS", roster=[*APP, "playtester"])
    route = deterministic_route(state)
    assert route.next_agent == "FINISH" and "no flow" in route.reason


@pytest.mark.parametrize(
    ("state", "target"),
    [
        (after("game_designer", "GDD...\nOUTCOME: SPEC_READY"), "game_architect"),
        (after("game_architect", "Netcode...\nOUTCOME: ART_NEEDED"), "game_artist"),
        (after("game_artist", "Sprites.\nOUTCOME: ASSETS_READY"), "art_reviewer"),
        (after("art_reviewer", "Knight cropped.\nOUTCOME: FIX_ART"), "game_artist"),
        (after("art_reviewer", "OUTCOME: FIX_ART", loop_counts={"art": 2}), "FINISH"),
        (after("art_reviewer", "Looks good.\nOUTCOME: PASS"), "coder"),
        (after("code_reviewer", "OUTCOME: PASS"), "game_security"),
        (after("game_security", "OUTCOME: PASS"), "playtester"),
        (after("playtester", "OUTCOME: FIX_DESIGN"), "game_designer"),
        (after("playtester", "OUTCOME: PASS"), "FINISH"),
        # Without the artist, art requests go straight to the coder.
        (after("game_architect", "OUTCOME: ART_NEEDED", roster=["game_architect", "coder"]), "coder"),
    ],
)
def test_game_flow_routes(state, target):
    route = deterministic_route({"team": "game", **state})
    assert route.next_agent == target


@pytest.mark.parametrize(
    ("state", "target"),
    [
        (after("devops_architect", "Use overlays.\nOUTCOME: READY"), "k8s_engineer"),
        (after("k8s_engineer", "Wrote overlays.", wrote_files=True), "cybersec"),
        (after("k8s_engineer", "Which ingress?\nOUTCOME: QUESTIONS", wrote_files=True), "devops_architect"),
        (after("cybersec", "Root container.\nOUTCOME: FIX_ENGINEER"), "k8s_engineer"),
        (after("cybersec", "OUTCOME: PASS"), "tech_writer"),
        (after("tech_writer", "Runbook updated.", wrote_files=True), "release_manager"),
        (after("release_manager", "PR opened."), "FINISH"),
        # Without the writer, a passed review goes straight to the release manager.
        (after("cybersec", "OUTCOME: PASS", roster=["cybersec", "release_manager"]), "release_manager"),
    ],
)
def test_devops_flow_routes(state, target):
    assert deterministic_route({"team": "devops", **state}).next_agent == target


@pytest.mark.parametrize(
    ("state", "target"),
    [
        (after("game_designer", "GDD.\nOUTCOME: SPEC_READY"), "engine_architect"),
        (after("engine_architect", "OUTCOME: ART_NEEDED"), "game_artist"),
        (after("code_reviewer", "OUTCOME: PASS"), "playtester"),
        # Optional roles are skipped until hired.
        (after("playtester", "Level 3 unwinnable.\nOUTCOME: FIX_LEVEL"), "game_designer"),
        (after("playtester", "OUTCOME: FIX_LEVEL", roster=["level_designer"]), "level_designer"),
        (after("level_designer", "Wrote levels.", wrote_files=True, roster=["level_designer", "playtester"]),
         "playtester"),
    ],
)
def test_offline_game_flow_routes(state, target):
    assert deterministic_route({"team": "game_offline", **state}).next_agent == target


@pytest.mark.parametrize(
    ("state", "target"),
    [
        # Unfinished work is never passed down the pipeline, even if files were written.
        (after("coder", "PROGRESS (incomplete)", wrote_files=True, unfinished_agent="coder"), "FINISH"),
        (after("code_reviewer", "OUTCOME: PASS", unfinished_agent="code_reviewer"), "FINISH"),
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
