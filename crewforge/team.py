"""Role catalog and team presets, loaded from files outside the code.

- `roles/<name>.md`: one hireable role: YAML front matter (model, tools, ...) followed by its prompt.
- `teams/<name>.yaml`: a preset: who is on the team, who is optional, and how work flows between them.

A chat session stores its team name and roster (the active roles) in the graph state, so hiring and
firing apply to that session only and survive restarts. Each role ends its reply with an
`OUTCOME: <NAME>` line; the team's flow maps outcomes to the next role. The outcome lines a role may
use are generated from the flow and the current roster, so role prompts never name other roles' routes.
"""

import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from .config import FINISH, _env_int, _env_str, settings
from .sandbox import DEFAULT_PROFILE, SandboxProfile, load_profiles

log = logging.getLogger(__name__)

USER = "user"  # flow target: hand control back to the user
NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
OUTCOME_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
FRONT_MATTER_RE = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.S)


class TeamConfigError(ValueError):
    """A role or team file is invalid."""


@dataclass(frozen=True)
class AgentConfig:
    name: str
    model: str
    temperature: float
    prompt: str
    description: str  # shown to the router LLM and in /team
    mcp_servers: tuple[str, ...] = ()
    local_tools: tuple[str, ...] = ()
    max_tool_steps: int = 15
    aliases: tuple[str, ...] = ()
    sandbox_profiles: tuple[str, ...] = ()  # run_in_podman profiles; the first is the default


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _as_list(value: Any) -> Any:
    return [value] if isinstance(value, str) else value


# One role, or a fallback list: the first role on the team wins; `user` (or none on the team) ends the run.
Targets = Annotated[list[str], BeforeValidator(_as_list)]


class RoleSpec(_Strict):
    description: str
    model: str
    temperature: float = 0.2
    tools: list[str] = []
    mcp_servers: list[str] = []
    max_tool_steps: int | None = Field(default=None, ge=1)
    aliases: list[str] = []
    sandbox_profiles: list[str] = []


class Outcome(_Strict):
    to: Targets = Field(min_length=1)
    when: str
    loop: str | None = None  # counted per user message, capped by the team's `loops`


class RoleFlow(_Strict):
    outcomes: dict[str, Outcome] = {}
    files_written: Targets | None = None  # next step when the role wrote files and gave no outcome
    default: Targets = [USER]
    no_outcome: str | None = None  # when the role may end without an outcome line


class TeamPreset(_Strict):
    name: str = Field(default="", exclude=True)  # the file name
    description: str = ""
    purpose: str
    entry: Targets = Field(min_length=1)
    roles: list[str] = Field(min_length=1)
    optional: list[str] = []
    loops: dict[str, int] = {}
    max_turns: int | None = Field(default=None, ge=1)  # agent turns per user message
    router_hints: dict[str, str] = {}
    flow: dict[str, RoleFlow] = {}

    @property
    def members(self) -> list[str]:
        return [*self.roles, *self.optional]

    @property
    def turn_limit(self) -> int:
        return self.max_turns or settings.max_turns_per_user_message

    @property
    def recursion_limit(self) -> int:
        # Each agent turn costs 2 parent steps (supervisor + agent); leave headroom.
        return 2 * self.turn_limit + 5

    def loop_limit(self, loop: str) -> int:
        return _env_int(f"MAX_{loop.upper()}_ROUNDS", self.loops[loop])


def _read_front_matter(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8")
    match = FRONT_MATTER_RE.match(text)
    if not match:
        raise TeamConfigError(f"{path}: missing '---' front matter with at least model and description")
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise TeamConfigError(f"{path}: invalid YAML front matter: {exc}") from None
    if not isinstance(meta, dict):
        raise TeamConfigError(f"{path}: front matter must be a mapping")
    return meta, text[match.end():].strip()


def _validation_message(path: Path, exc: ValidationError) -> str:
    problems = "; ".join(
        f"{'.'.join(str(p) for p in err['loc']) or '(root)'}: {err['msg']}" for err in exc.errors()
    )
    return f"{path}: {problems}"


def load_role(path: Path) -> AgentConfig:
    name = path.stem
    if not NAME_RE.match(name) or name == USER:
        raise TeamConfigError(f"{path}: role file names must be lowercase snake_case and not '{USER}'")
    meta, prompt = _read_front_matter(path)
    try:
        spec = RoleSpec.model_validate(meta)
    except ValidationError as exc:
        raise TeamConfigError(_validation_message(path, exc)) from None
    if not prompt:
        raise TeamConfigError(f"{path}: the role prompt after the front matter is empty")
    env = name.upper()
    # Per-role env overrides, e.g. CODER_MODEL=..., CODER_MAX_TOOL_STEPS=25.
    return AgentConfig(
        name=name,
        model=_env_str(f"{env}_MODEL", spec.model),
        temperature=spec.temperature,
        prompt=prompt,
        description=" ".join(spec.description.split()),
        mcp_servers=tuple(spec.mcp_servers),
        local_tools=tuple(spec.tools),
        max_tool_steps=_env_int(f"{env}_MAX_TOOL_STEPS", spec.max_tool_steps or settings.max_tool_steps),
        aliases=tuple(a.lower() for a in spec.aliases),
        sandbox_profiles=tuple(spec.sandbox_profiles),
    )


def load_team(path: Path) -> TeamPreset:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise TeamConfigError(f"{path}: invalid YAML: {exc}") from None
    if not isinstance(data, dict):
        raise TeamConfigError(f"{path}: a team file must be a mapping")
    try:
        team = TeamPreset.model_validate(data)
    except ValidationError as exc:
        raise TeamConfigError(_validation_message(path, exc)) from None
    team.name = path.stem
    return team


def team_errors(team: TeamPreset, roles: Mapping[str, AgentConfig]) -> list[str]:
    """Problems that would make the team's flow unusable."""
    errors: list[str] = []

    def check_targets(targets: Iterable[str], where: str) -> None:
        errors.extend(f"{where}: unknown role {t!r}" for t in targets if t != USER and t not in roles)

    seen: set[str] = set()
    for role in team.members:
        if role in seen:
            errors.append(f"roles/optional: {role!r} is listed twice")
        seen.add(role)
    check_targets(team.members, "roles/optional")
    errors.extend(f"entry: {r!r} is not in roles or optional" for r in team.entry if r not in seen)
    check_targets(team.router_hints, "router_hints")
    errors.extend(f"loops.{name}: the limit must be >= 0" for name, limit in team.loops.items() if limit < 0)
    for role, flow in team.flow.items():
        check_targets([role], "flow")
        for name, outcome in flow.outcomes.items():
            where = f"flow.{role}.outcomes.{name}"
            if not OUTCOME_NAME_RE.match(name):
                errors.append(f"{where}: outcome names must be UPPER_SNAKE_CASE")
            check_targets(outcome.to, where)
            if outcome.loop and outcome.loop not in team.loops:
                errors.append(f"{where}: loop {outcome.loop!r} has no limit in 'loops'")
        check_targets(flow.files_written or [], f"flow.{role}.files_written")
        check_targets(flow.default, f"flow.{role}.default")
    return errors


@dataclass
class Catalog:
    roles: dict[str, AgentConfig]
    teams: dict[str, TeamPreset]
    profiles: dict[str, SandboxProfile] = field(default_factory=lambda: {DEFAULT_PROFILE: SandboxProfile()})

    def sandbox_profiles(self, role: str) -> list[str]:
        """Profiles a role may use in run_in_podman; the first is its default."""
        return list(self.roles[role].sandbox_profiles) or [next(iter(self.profiles))]

    def team(self, name: str | None) -> TeamPreset:
        preset = self.teams.get(name or settings.team)
        if preset is None:
            log.warning("Team preset %r not found; using %r.", name, settings.team)
            preset = self.teams[settings.team]
        return preset

    def resolve_role(self, name: str, among: Iterable[str] = ()) -> str | None:
        """Role for a name or alias. An alias shared by several roles picks the one in `among`."""
        name = name.lower()
        if name in self.roles:
            return name
        matches = [r for r, config in self.roles.items() if name in config.aliases]
        active = [r for r in matches if r in set(among)]
        return (active or matches or [None])[0]


def load_catalog(
    roles_dir: Path | None = None, teams_dir: Path | None = None, profiles_file: Path | None = None
) -> Catalog:
    """Load and validate all roles, team presets and sandbox profiles. Raises TeamConfigError listing
    every problem."""
    from .tools import LOCAL_TOOLS

    roles_dir = roles_dir or settings.roles_dir
    teams_dir = teams_dir or settings.teams_dir
    profiles, errors = load_profiles(profiles_file)

    roles: dict[str, AgentConfig] = {}
    for path in sorted(roles_dir.glob("*.md")):
        try:
            role = load_role(path)
        except TeamConfigError as exc:
            errors.append(str(exc))
            continue
        unknown = [t for t in role.local_tools if t not in LOCAL_TOOLS]
        if unknown:
            errors.append(f"{path}: unknown tools {unknown}; available: {sorted(LOCAL_TOOLS)}")
        if role.sandbox_profiles and "run_in_podman" not in role.local_tools:
            errors.append(f"{path}: sandbox_profiles needs the run_in_podman tool")
        unknown = [p for p in role.sandbox_profiles if p not in profiles]
        if unknown and profiles:
            errors.append(f"{path}: unknown sandbox profiles {unknown}; available: {sorted(profiles)}")
        roles[role.name] = role
    if not roles:
        errors.append(f"No roles (*.md) found in {roles_dir}")
    for role in roles.values():
        errors.extend(
            f"{role.name}: alias {alias!r} is the name of another role"
            for alias in role.aliases
            if alias in roles and alias != role.name
        )

    teams: dict[str, TeamPreset] = {}
    for path in sorted([*teams_dir.glob("*.yaml"), *teams_dir.glob("*.yml")]):
        try:
            team = load_team(path)
        except TeamConfigError as exc:
            errors.append(str(exc))
            continue
        errors.extend(f"{path}: {e}" for e in team_errors(team, roles))
        teams[team.name] = team
    if settings.team not in teams:
        errors.append(f"Default team {settings.team!r} (TEAM) not found in {teams_dir}; have {sorted(teams)}")

    if errors:
        raise TeamConfigError("Invalid role/team configuration:\n- " + "\n- ".join(errors))
    return Catalog(roles, teams, profiles)


_catalog: Catalog | None = None


def catalog() -> Catalog:
    global _catalog
    if _catalog is None:
        _catalog = load_catalog()
    return _catalog


def reload_catalog() -> Catalog:
    """Re-read roles/ and teams/. On an error the catalog in use stays unchanged."""
    global _catalog
    _catalog = load_catalog()
    return _catalog


def save_team(team: TeamPreset, path: Path) -> None:
    data = team.model_dump(exclude_defaults=True)
    data = {"description": team.description, "purpose": team.purpose, **data}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110), encoding="utf-8")


# ---------------------------------------------------------------------------
# Per-session view: the team name and roster stored in the graph state.
# ---------------------------------------------------------------------------
def current_team(state: Mapping) -> TeamPreset:
    return catalog().team(state.get("team"))


def active_roster(state: Mapping, team: TeamPreset | None = None) -> list[str]:
    """Active roles of the session; the preset's default roster until the session changes it."""
    roster = state.get("roster")
    if roster is None:
        roster = (team or current_team(state)).roles
    roles = catalog().roles
    return [r for r in roster if r in roles]


def resolve_targets(targets: Iterable[str], roster: Sequence[str]) -> str:
    """First target on the team, or FINISH (back to the user)."""
    for target in targets:
        if target == USER:
            return FINISH
        if target in roster:
            return target
    return FINISH


def entry_role(team: TeamPreset, roster: Sequence[str]) -> str | None:
    return next((r for r in team.entry if r in roster), None)


def _label(target: str) -> str:
    return "the user" if target == FINISH else target


def outcome_instructions(team: TeamPreset, role: str, roster: Sequence[str]) -> str:
    """The outcome lines `role` may end with, and where each one goes with the current roster."""
    flow = team.flow.get(role)
    if flow is None or not flow.outcomes:
        return ""
    lines = [
        "End your response with exactly one of these lines, on its own line, and do not write the "
        "outcome format anywhere else:"
    ]
    for name, outcome in flow.outcomes.items():
        target = _label(resolve_targets(outcome.to, roster))
        lines.append(f"- OUTCOME: {name} if {outcome.when} (goes to {target}).")
    if flow.no_outcome:
        target = _label(resolve_targets(flow.default, roster))
        if flow.files_written:
            written = _label(resolve_targets(flow.files_written, roster))
            target = f"{written} if you wrote files, otherwise to {target}"
        lines.append(f"Write no outcome line if {flow.no_outcome}; your reply then goes to {target}.")
    return "\n".join(lines)


def team_instructions(team: TeamPreset, role: str, roster: Sequence[str]) -> str:
    """Who the role works with, plus its outcome lines; appended to the role prompt each turn."""
    others = [r for r in roster if r != role]
    context = f"You are the {role} in {team.purpose}" + (
        f", together with {', '.join(others)} and the user." if others else ", working with the user."
    )
    outcomes = outcome_instructions(team, role, roster)
    return f"{context}\n{outcomes}" if outcomes else context


def _edges(team: TeamPreset, roster: Sequence[str]) -> list[tuple[str, str, str]]:
    """(from, label, to) for every route of the active roles, after fallbacks."""
    edges = []
    for role in roster:
        flow = team.flow.get(role)
        if flow is None:
            edges.append((role, "done", FINISH))
            continue
        for name, outcome in flow.outcomes.items():
            label = name + (f" [{outcome.loop} loop]" if outcome.loop else "")
            edges.append((role, label, resolve_targets(outcome.to, roster)))
        if flow.files_written:
            edges.append((role, "files written", resolve_targets(flow.files_written, roster)))
        other = "no outcome" if flow.outcomes else "otherwise" if flow.files_written else "done"
        edges.append((role, other, resolve_targets(flow.default, roster)))
    return edges


def describe_flow(team: TeamPreset, roster: Sequence[str]) -> str:
    entry = entry_role(team, roster)
    lines = [f"New requests → {entry or 'router picks a role'}"]
    current = None
    for source, label, target in _edges(team, roster):
        if source != current:
            lines.append(f"{source}{'' if source in team.flow else ' (no flow: consultant)'}:")
            current = source
        lines.append(f"  {label} → {'you' if target == FINISH else target}")
    if team.loops:
        limits = ", ".join(f"{name} {team.loop_limit(name)}" for name in team.loops)
        lines.append(f"Loop limits per message: {limits}")
    return "\n".join(lines)


def flow_mermaid(team: TeamPreset, roster: Sequence[str]) -> str:
    lines = ["flowchart LR", "  user((user))"]
    entry = entry_role(team, roster)
    if entry:
        lines.append(f"  user -- new request --> {entry}")
    for source, label, target in _edges(team, roster):
        lines.append(f'  {source} -- "{label}" --> {USER if target == FINISH else target}')
    return "\n".join(lines)
