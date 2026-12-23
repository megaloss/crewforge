"""Supervisor: deterministic dev-cycle routing with an LLM fallback for new user requests."""

import logging
import re
from dataclasses import dataclass
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from .config import AGENTS, FINISH, settings
from .context import router_transcript
from .llm import LLMFactory
from .state import TeamState

log = logging.getLogger(__name__)

ROUTES = (*AGENTS, FINISH)
REVIEWERS = {"code_reviewer", "cybersec"}
ALIASES = {
    "design": "designer",
    "architect": "system_architect",
    "arch": "system_architect",
    "reviewer": "code_reviewer",
    "review": "code_reviewer",
    "security": "cybersec",
    "sec": "cybersec",
}

# Tolerates markdown decoration such as "**VERDICT: PASS**" or "> VERDICT: PASS".
_PREFIX = r"^[\s>*_#`-]*"
_SEP = r"[\s*_`]*:[\s*_`]*"
VERDICT_RE = re.compile(_PREFIX + r"VERDICT" + _SEP + r"(PASS|FIX_CODER|FIX_ARCH)\b", re.I | re.M)
HANDOFF_RE = re.compile(_PREFIX + r"HANDOFF" + _SEP + r"(ARCHITECT|CODER|DESIGNER)\b", re.I | re.M)
MENTION_RE = re.compile(r"^\s*@(\w+)")
CONTINUE_RE = re.compile(r"^\s*(continue|go on|keep going|resume|proceed)\b", re.I)


def supervisor_prompt() -> str:
    roles = "\n".join(f"- {a.name}: {a.description}" for a in AGENTS.values())
    entry = "designer" if "designer" in AGENTS else "system_architect"
    return (
        "You coordinate an app-dev team chatting with a vibecoder (the user).\n"
        f"Available roles:\n{roles}\n"
        "- FINISH: return control to the user (small talk, or nothing for the team to do).\n\n"
        "Guidelines:\n"
        f"- For a new app or feature idea, pick {entry}.\n"
        "- For a purely technical design question, pick system_architect.\n"
        "- For a small, clear code change or bug fix, pick coder.\n"
        "- If the user is answering questions a role just asked, pick that role.\n"
        "- If the user asks a specific role directly, pick that role.\n"
        "Pick the role that should act on the user's latest message."
    )


class RouteDecision(BaseModel):
    """Which team member should act next."""

    next_agent: Literal[ROUTES] = Field(description="Role to act next, or FINISH.")  # type: ignore[valid-type]
    reason: str = Field(default="", description="Short reason for the choice.")


@dataclass(frozen=True)
class Route:
    next_agent: str
    reason: str
    revision_count: int | None = None
    design_rounds: int | None = None


def extract_verdict(text: str) -> str | None:
    """Return the last `VERDICT:` line's value; earlier ones may be echoed instructions."""
    matches = VERDICT_RE.findall(text)
    return matches[-1].upper() if matches else None


def extract_handoff(text: str) -> str | None:
    """Return the last `HANDOFF:` target (ARCHITECT, CODER or DESIGNER), if any."""
    matches = HANDOFF_RE.findall(text)
    return matches[-1].upper() if matches else None


def mentioned_agent(text: str) -> str | None:
    match = MENTION_RE.match(text)
    if not match:
        return None
    name = match.group(1).lower()
    name = ALIASES.get(name, name)
    return name if name in AGENTS else None


def deterministic_route(state: TeamState) -> Route | None:
    """Route without an LLM where the dev cycle dictates the next step.

    Returns None when the user just spoke and no role was @mentioned.
    """
    turns = state.get("turn_count", 0)
    revisions = state.get("revision_count", 0)
    messages = state.get("messages", [])
    latest = messages[-1] if messages else None

    if turns >= settings.max_turns_per_user_message:
        return Route(FINISH, f"Hit max turns per message ({settings.max_turns_per_user_message}).")
    if latest is None:
        return Route(FINISH, "Nothing to do.")

    if latest.type == "human":
        target = mentioned_agent(latest.text)
        if target:
            return Route(target, "Addressed directly by the user.")
        unfinished = state.get("unfinished_agent")
        if unfinished in AGENTS and CONTINUE_RE.match(latest.text):
            return Route(unfinished, f"Resuming {unfinished}'s unfinished work.")
        return None

    speaker = state.get("last_agent")
    text = latest.text

    if speaker and speaker == state.get("unfinished_agent"):
        # Don't pass half-done work down the pipeline; let the user decide.
        return Route(
            FINISH,
            f"{speaker} ran out of tool steps. Type 'continue' (or '@{speaker} ...') to resume.",
        )

    if speaker == "designer":
        if extract_handoff(text) == "ARCHITECT":
            return Route("system_architect", "Product spec ready, sending to architect.")
        return Route(FINISH, "Designer needs input from you.")

    if speaker == "system_architect":
        handoff = extract_handoff(text)
        if handoff == "CODER":
            return Route("coder", "Architecture ready, sending to coder.")
        if handoff == "DESIGNER":
            if "designer" not in AGENTS:
                return Route(FINISH, "Architect needs answers from you.")
            rounds = state.get("design_rounds", 0)
            limit = settings.max_design_rounds
            if rounds >= limit:
                return Route(FINISH, f"Hit max design rounds ({limit}); architect needs answers from you.")
            return Route(
                "designer",
                f"Architect sent questions/push-back to designer ({rounds + 1}/{limit}).",
                design_rounds=rounds + 1,
            )
        return Route(FINISH, "Architect answered without handing off.")

    if speaker == "coder":
        if state.get("wrote_files"):
            return Route("code_reviewer", "Code written, sending for review.")
        return Route(FINISH, "Coder made no file changes.")

    if speaker in REVIEWERS:
        verdict = extract_verdict(text)
        if verdict in {"FIX_CODER", "FIX_ARCH"}:
            if revisions >= settings.max_revisions:
                return Route(FINISH, f"Hit max revisions ({settings.max_revisions}).")
            target = "coder" if verdict == "FIX_CODER" else "system_architect"
            return Route(
                target,
                f"{speaker} requested {verdict} ({revisions + 1}/{settings.max_revisions}).",
                revision_count=revisions + 1,
            )
        if speaker == "code_reviewer":
            why = "Code review passed" if verdict == "PASS" else "No explicit review verdict"
            return Route("cybersec", f"{why}; running security check.")
        if verdict == "PASS":
            return Route(FINISH, "Code review and security check passed.")
        return Route(FINISH, "No explicit verdict from cybersec.")

    return Route(FINISH, f"Unknown last speaker {speaker!r}.")


def build_supervisor_node(llm_factory: LLMFactory):
    llm = llm_factory(settings.supervisor_model, 0.0)
    router = llm.with_structured_output(
        RouteDecision, method="function_calling", include_raw=True
    )
    system = SystemMessage(content=supervisor_prompt())

    async def llm_route(state: TeamState) -> Route:
        transcript = router_transcript(state["messages"], settings.router_history_messages)
        result = await router.ainvoke([system, HumanMessage(content=transcript)])
        decision = result.get("parsed") if isinstance(result, dict) else result
        if isinstance(decision, RouteDecision):
            return Route(decision.next_agent, decision.reason)
        log.debug("Router could not parse response: %r", result)
        return Route(
            FINISH,
            "Router could not decide. Address a role directly, e.g. '@coder fix the login bug'.",
        )

    async def supervisor_node(state: TeamState) -> dict:
        route = deterministic_route(state) or await llm_route(state)
        log.debug("[ROUTER -> %s]: %s", route.next_agent, route.reason)
        update: dict = {"next_agent": route.next_agent, "route_reason": route.reason}
        if route.next_agent != FINISH:
            update["turn_count"] = state.get("turn_count", 0) + 1
        if route.revision_count is not None:
            update["revision_count"] = route.revision_count
        if route.design_rounds is not None:
            update["design_rounds"] = route.design_rounds
        return update

    return supervisor_node
