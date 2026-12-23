"""Supervisor: deterministic routing from the team's flow, with an LLM fallback for new user requests."""

import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field, create_model

from .config import FINISH, settings
from .context import router_transcript
from .llm import LLMFactory
from .state import TeamState
from .team import TeamPreset, active_roster, catalog, current_team, entry_role, resolve_targets

log = logging.getLogger(__name__)

# Tolerates markdown decoration such as "**OUTCOME: PASS**" or "> OUTCOME: PASS".
_PREFIX = r"^[\s>*_#`-]*"
_SEP = r"[\s*_`]*:[\s*_`]*"
OUTCOME_RE = re.compile(_PREFIX + r"OUTCOME" + _SEP + r"([A-Z][A-Z0-9_]*)\b", re.I | re.M)
MENTION_RE = re.compile(r"^\s*@(\w+)")
CONTINUE_RE = re.compile(r"^\s*(continue|go on|keep going|resume|proceed)\b", re.I)


def supervisor_prompt(team: TeamPreset, roster: list[str]) -> str:
    roles = catalog().roles
    members = "\n".join(f"- {name}: {roles[name].description}" for name in roster)
    guidelines = []
    entry = entry_role(team, roster)
    if entry:
        guidelines.append(f"- For a new idea or feature request, pick {entry}.")
    guidelines += [
        f"- {hint.strip().rstrip('.')}, pick {role}."
        for role, hint in team.router_hints.items()
        if role in roster
    ]
    return (
        f"You coordinate {team.purpose} chatting with a vibecoder (the user).\n"
        f"Available roles:\n{members}\n"
        "- FINISH: return control to the user (small talk, or nothing for the team to do).\n\n"
        "Guidelines:\n"
        + "".join(f"{line}\n" for line in guidelines)
        + "- If the user is answering questions a role just asked, pick that role.\n"
        "- If the user asks a specific role directly, pick that role.\n"
        "Pick the role that should act on the user's latest message."
    )


@lru_cache(maxsize=32)
def route_decision_model(routes: tuple[str, ...]) -> type[BaseModel]:
    """Structured-output schema limited to the roles currently on the team."""
    return create_model(
        "RouteDecision",
        __doc__="Which team member should act next.",
        next_agent=(Literal[routes], Field(description="Role to act next, or FINISH.")),
        reason=(str, Field(default="", description="Short reason for the choice.")),
    )


@dataclass(frozen=True)
class Route:
    next_agent: str
    reason: str
    loop: str | None = None  # flow loop this route counts a round of


def extract_outcome(text: str) -> str | None:
    """Return the last `OUTCOME:` line's value; earlier ones may be echoed instructions."""
    matches = OUTCOME_RE.findall(text)
    return matches[-1].upper() if matches else None


def mentioned_role(text: str, roster: list[str]) -> str | None:
    """Role named by a leading @mention (name or alias), whether or not it is on the team."""
    match = MENTION_RE.match(text)
    return catalog().resolve_role(match.group(1), among=roster) if match else None


def _flow_route(state: TeamState, team: TeamPreset, roster: list[str], speaker: str) -> Route:
    flow = team.flow.get(speaker)
    if flow is None:
        return Route(FINISH, f"{speaker} answered (no flow for this role).")
    outcome = extract_outcome(state["messages"][-1].text)
    loop = None
    if outcome in flow.outcomes:
        label, targets, loop = outcome, flow.outcomes[outcome].to, flow.outcomes[outcome].loop
    elif flow.files_written and state.get("wrote_files"):
        label, targets = "files written", flow.files_written
    else:
        label, targets = (f"unknown outcome {outcome}" if outcome else "no outcome"), flow.default

    target = resolve_targets(targets, roster)
    if target == FINISH:
        return Route(FINISH, f"{speaker}: {label}; back to you.")
    if loop:
        rounds, limit = (state.get("loop_counts") or {}).get(loop, 0), team.loop_limit(loop)
        if rounds >= limit:
            return Route(FINISH, f"Hit max {loop} rounds ({limit}); {speaker} needs you.")
        return Route(target, f"{speaker}: {label} → {target} ({loop} {rounds + 1}/{limit}).", loop=loop)
    return Route(target, f"{speaker}: {label} → {target}.")


def deterministic_route(state: TeamState) -> Route | None:
    """Route without an LLM wherever the team's flow dictates the next step.

    Returns None when the user just spoke and no role was @mentioned.
    """
    team = current_team(state)
    roster = active_roster(state, team)
    turns = state.get("turn_count", 0)
    messages = state.get("messages", [])
    latest = messages[-1] if messages else None

    if turns >= team.turn_limit:
        return Route(FINISH, f"Hit max turns per message ({team.turn_limit}).")
    if latest is None:
        return Route(FINISH, "Nothing to do.")
    if not roster:
        return Route(FINISH, "Nobody is on the team. Use /hire <role>.")

    if latest.type == "human":
        target = mentioned_role(latest.text, roster)
        if target in roster:
            return Route(target, "Addressed directly by the user.")
        if target:
            return Route(FINISH, f"{target} is not on the team. Use '/hire {target}' first.")
        unfinished = state.get("unfinished_agent")
        if unfinished in roster and CONTINUE_RE.match(latest.text):
            return Route(unfinished, f"Resuming {unfinished}'s unfinished work.")
        return None

    speaker = state.get("last_agent")
    if speaker and speaker == state.get("unfinished_agent"):
        # Don't pass half-done work down the pipeline; let the user decide.
        return Route(
            FINISH,
            f"{speaker} ran out of tool steps. Type 'continue' (or '@{speaker} ...') to resume.",
        )
    if not speaker:
        return Route(FINISH, "Unknown last speaker.")
    return _flow_route(state, team, roster, speaker)


def build_supervisor_node(llm_factory: LLMFactory):
    llm = llm_factory(settings.supervisor_model, 0.0)

    async def llm_route(state: TeamState, team: TeamPreset, roster: list[str]) -> Route:
        schema = route_decision_model((*roster, FINISH))
        router = llm.with_structured_output(schema, method="function_calling", include_raw=True)
        system = SystemMessage(content=supervisor_prompt(team, roster))
        transcript = router_transcript(state["messages"], settings.router_history_messages)
        result = await router.ainvoke([system, HumanMessage(content=transcript)])
        decision = result.get("parsed") if isinstance(result, dict) else result
        if isinstance(decision, schema):
            return Route(decision.next_agent, decision.reason)
        log.debug("Router could not parse response: %r", result)
        return Route(
            FINISH,
            "Router could not decide. Address a role directly, e.g. '@coder fix the login bug'.",
        )

    async def supervisor_node(state: TeamState) -> dict:
        team = current_team(state)
        roster = active_roster(state, team)
        route = deterministic_route(state) or await llm_route(state, team, roster)
        log.debug("[ROUTER -> %s]: %s", route.next_agent, route.reason)
        update: dict = {"next_agent": route.next_agent, "route_reason": route.reason, "route_loop": ""}
        # Pin the session to its team, so a later TEAM change or preset edit doesn't reshuffle it.
        if "team" not in state:
            update["team"] = team.name
        if "roster" not in state:
            update["roster"] = roster
        if route.next_agent != FINISH:
            update["turn_count"] = state.get("turn_count", 0) + 1
        if route.loop:
            counts = dict(state.get("loop_counts") or {})
            counts[route.loop] = counts.get(route.loop, 0) + 1
            update["loop_counts"] = counts
            update["route_loop"] = f"{route.loop} {counts[route.loop]}/{team.loop_limit(route.loop)}"
        return update

    return supervisor_node
