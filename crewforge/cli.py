"""Interactive CLI chat loop."""

import asyncio
import logging
import re
import sys
import termios
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.errors import GraphRecursionError
from langgraph.types import Command, Interrupt
from prompt_toolkit import PromptSession
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings

from .config import FINISH, settings
from .graph import build_app
from .llm import LLMFactory, make_openrouter_llm
from .searxng import searxng_service
from .team import (
    NAME_RE,
    TeamConfigError,
    TeamPreset,
    active_roster,
    catalog,
    current_team,
    describe_flow,
    flow_mermaid,
    load_team,
    reload_catalog,
    save_team,
)
from .workspace import escape_control_chars

log = logging.getLogger("crewforge")
DEFAULT_THREAD = "vibecoder-session-1"
MAX_LISTED_SESSIONS = 20


def _short(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def flush_typeahead() -> None:
    """Drop keystrokes/pasted text typed before a prompt, so they can't answer it by accident."""
    if sys.stdin.isatty():
        try:
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
        except (termios.error, OSError):
            pass


class MessageReader:
    """Reads one chat message. On a terminal, a multi-line paste stays one message (bracketed
    paste); Esc+Enter / Alt+Enter inserts a newline. Without a terminal it falls back to input()."""

    def __init__(self, prompt_input=None, prompt_output=None):
        self._interactive = prompt_input is not None or sys.stdin.isatty()
        self._session = None
        self._io = {"input": prompt_input, "output": prompt_output} if prompt_input is not None else {}

    def _prompt_session(self) -> PromptSession:
        if self._session is None:
            bindings = KeyBindings()

            @bindings.add("escape", "enter")
            def _newline(event) -> None:
                event.current_buffer.insert_text("\n")

            self._session = PromptSession(
                history=InMemoryHistory(),
                key_bindings=bindings,
                prompt_continuation=lambda width, line_number, wrap_count: "... ".rjust(width),
                **self._io,
            )
        return self._session

    async def read(self, prompt: str) -> str:
        if not self._interactive:
            return input(prompt)
        return await self._prompt_session().prompt_async(prompt)


def _describe_tool_call(call: dict) -> str:
    args = call.get("args") or {}
    if call["name"] == "search_files":
        where = args.get("path") or "."
        return f"search_files({_short(args.get('pattern', ''), 60)!r} in {where})"
    if call["name"] == "view_image":
        return f"view_image({_short(', '.join(args.get('paths') or []))})"
    if call["name"] == "remote_exec":
        return f"remote_exec({args.get('target')}: {_short(args.get('command', ''))})"
    if call["name"] == "remote_upload":
        return f"remote_upload({args.get('target')}{', delete' if args.get('delete') else ''})"
    key = next((k for k in ("path", "command", "query", "prompt") if k in args), None)
    detail = _short(args[key]) if key else ""
    tags = [args["profile"]] if call["name"] == "run_in_podman" and args.get("profile") else []
    if call["name"] == "run_in_podman" and args.get("network"):
        tags.append("network")
    suffix = f" [{', '.join(tags)}]" if tags else ""
    return f"{call['name']}({detail}){suffix}"


class TeamCommandError(Exception):
    pass


class ChatSession:
    def __init__(
        self, app, thread_id: str, stack: AsyncExitStack, checkpointer=None,
        llm_factory: LLMFactory = make_openrouter_llm,
    ):
        self.app = app
        self.stack = stack
        self.checkpointer = checkpointer
        self.llm_factory = llm_factory
        self.config = {"configurable": {"thread_id": thread_id}}

    @classmethod
    async def open(cls, thread_id: str, llm_factory: LLMFactory = make_openrouter_llm) -> "ChatSession":
        stack = AsyncExitStack()
        try:
            settings.db_path.parent.mkdir(parents=True, exist_ok=True)
            checkpointer = await stack.enter_async_context(
                AsyncSqliteSaver.from_conn_string(str(settings.db_path))
            )
            app = await build_app(checkpointer, llm_factory)
        except BaseException:
            await stack.aclose()
            raise
        return cls(app, thread_id, stack, checkpointer, llm_factory)

    async def close(self) -> None:
        await self.stack.aclose()

    async def status(self) -> tuple[int, list[Interrupt]]:
        snapshot = await self.app.aget_state(self.config)
        messages = snapshot.values.get("messages", []) if snapshot.values else []
        return len(messages), list(snapshot.interrupts)

    async def send(self, text: str) -> list[Interrupt]:
        payload = {"messages": [HumanMessage(content=text)], "turn_count": 0, "loop_counts": {}}
        return await self._run(payload)

    async def resume(self, answers: dict[str, Any]) -> list[Interrupt]:
        return await self._run(Command(resume=answers))

    # -- team management: the team name and roster live in this session's graph state --------------
    async def _team_values(self) -> tuple[dict, TeamPreset, list[str]]:
        snapshot = await self.app.aget_state(self.config)
        values = snapshot.values or {}
        team = current_team(values)
        return values, team, active_roster(values, team)

    async def team_status(self) -> tuple[TeamPreset, list[str]]:
        _, team, roster = await self._team_values()
        return team, roster

    async def _update_team(self, values: dict) -> None:
        _, pending = await self.status()
        if pending:
            raise TeamCommandError("A run is waiting for your approval; send a message to answer it first.")
        # Written as the supervisor finishing, so the graph stays idle until the next message.
        await self.app.aupdate_state(self.config, {**values, "next_agent": FINISH}, as_node="supervisor")

    @staticmethod
    def _ordered(team: TeamPreset, roster: list[str]) -> list[str]:
        order = {name: i for i, name in enumerate(team.members)}
        return sorted(roster, key=lambda r: order.get(r, len(order)))

    async def hire(self, name: str) -> str:
        _, team, roster = await self._team_values()
        role = catalog().resolve_role(name, among=team.members)
        if role is None:
            raise TeamCommandError(f"No role {name!r}. Roles: {', '.join(catalog().roles)}.")
        if role in roster:
            return f"{role} is already on the team."
        await self._update_team({"team": team.name, "roster": self._ordered(team, [*roster, role])})
        if role in team.flow:
            return f"Hired {role}."
        return (
            f"Hired {role}. Team '{team.name}' has no flow for it: it answers when addressed, "
            "then hands back to you."
        )

    async def fire(self, name: str) -> str:
        values, team, roster = await self._team_values()
        role = catalog().resolve_role(name, among=roster)
        if role not in roster:
            raise TeamCommandError(f"{role or name} is not on the team.")
        if len(roster) == 1:
            raise TeamCommandError(f"{role} is the last member; hire someone else first.")
        update = {"team": team.name, "roster": [r for r in roster if r != role]}
        if values.get("unfinished_agent") == role:
            update["unfinished_agent"] = ""
        await self._update_team(update)
        return f"Fired {role}. Its routes now go to the next role in each fallback list, or to you."

    async def load_team(self, name: str) -> str:
        preset = catalog().teams.get(name)
        if preset is None:
            raise TeamCommandError(f"No team preset {name!r}. Presets: {', '.join(catalog().teams)}.")
        await self._update_team(
            {"team": name, "roster": list(preset.roles), "loop_counts": {}, "unfinished_agent": ""}
        )
        return f"Switched to team '{name}': {', '.join(preset.roles)}."

    async def save_team(self, name: str) -> str:
        if not NAME_RE.match(name):
            raise TeamCommandError("Preset names must be lowercase snake_case, e.g. my_game.")
        path = settings.teams_dir / f"{name}.yaml"
        if path.exists() or name in catalog().teams:
            raise TeamCommandError(f"Preset {name!r} already exists ({path}).")
        _, team, roster = await self._team_values()
        preset = team.model_copy(
            update={"roles": roster, "optional": [r for r in team.members if r not in roster]}
        )
        save_team(preset, path)
        catalog().teams[name] = load_team(path)
        await self._update_team({"team": name, "roster": roster})
        return f"Saved {path}; this session now uses team '{name}'."

    async def reload(self) -> str:
        """Re-read roles/ and teams/ and rebuild the graph, keeping the chat history."""
        cat = reload_catalog()
        self.app = await build_app(self.checkpointer, self.llm_factory)
        return f"Reloaded {len(cat.roles)} roles and {len(cat.teams)} team presets."

    async def describe_team(self) -> str:
        _, team, roster = await self._team_values()
        roles = catalog().roles

        def rows(names: list[str]) -> list[str]:
            return [f"    {n:<18} {_short(roles[n].description, 90)}" for n in names]

        optional = [r for r in team.members if r not in roster and r in roles]
        others = [r for r in roles if r not in roster and r not in optional]
        lines = [f"Team '{team.name}': {team.description}", "  On the team:", *rows(roster)]
        if optional:
            lines += ["  Optional for this team (/hire <role>):", *rows(optional)]
        if others:
            lines += ["  Other roles (/hire <role>; no flow in this team):", *rows(others)]
        return "\n".join(lines)

    async def _run(self, payload) -> list[Interrupt]:
        team, _ = await self.team_status()
        config = {**self.config, "recursion_limit": team.recursion_limit}
        async for namespace, update in self.app.astream(
            payload, config, stream_mode="updates", subgraphs=True
        ):
            if namespace:
                self._print_agent_activity(namespace[0].split(":")[0], update)
                continue
            for node, output in update.items():
                if not isinstance(output, dict):
                    continue
                if node == "supervisor":
                    self._print_route(output)
                    continue
                for msg in output.get("messages", []):
                    if isinstance(msg, AIMessage) and msg.text:
                        print(f"\n[{node.upper()}]:\n{msg.text}\n")
        _, interrupts = await self.status()
        return interrupts

    @staticmethod
    def _print_route(output: dict) -> None:
        target = output.get("next_agent")
        reason = output.get("route_reason", "")
        if target == FINISH:
            print(f"  ■ {reason}")
            return
        loop = output.get("route_loop")
        suffix = f" ({loop})" if loop else ""
        print(f"  → {target}{suffix}" + (f": {reason}" if settings.verbose else ""))

    @staticmethod
    def _print_agent_activity(agent: str, update: dict) -> None:
        for node, output in update.items():
            if not isinstance(output, dict):
                continue
            for msg in output.get("messages", []):
                if node == "model" and isinstance(msg, AIMessage):
                    for call in msg.tool_calls:
                        print(f"    · {agent} → {_describe_tool_call(call)}")
                elif node == "tools" and settings.verbose:
                    print(f"      ↳ {_short(msg.text, 300)}")


APPROVAL_PROMPTS = {
    "network_approval": "wants NETWORK access in the sandbox for:",
    "web_search_approval": "wants to search the web for:",
    "image_approval": "wants to generate an image (costs money):",
    "mcp_write_approval": "wants to run a WRITE action via MCP:",
    "external_agent_approval": "wants to consult the external agent (it can read the workspace):",
    "remote_approval": "wants to run on a REMOTE server:",
}
# Request types the user allowed for the rest of this CLI session with 'a'.
ALWAYS_ALLOWED: set[str] = set()
SESSION_ALLOWABLE = {"web_search_approval", "image_approval", "external_agent_approval"}


def _ask_one(agent: str, request: dict, ask: Callable[[str], str]) -> bool:
    kind = request.get("type")
    title = f"{agent or 'Agent'} {APPROVAL_PROMPTS.get(kind, 'requests:')}"
    # The user must see exactly what runs: escape characters that could redraw the terminal line.
    detail = escape_control_chars(str(request.get("detail")))
    if kind in ALWAYS_ALLOWED:
        print(f"  ✓ {title} {detail} (allowed for this session)")
        return True
    print(f"\n  ⚠ {title}\n      {detail}")
    # Network access stays a per-command decision; searches can be allowed for the session.
    choices = "[y/N/a=allow all for this session]" if kind in SESSION_ALLOWABLE else "[y/N]"
    flush_typeahead()
    answer = ask(f"  Allow? {choices}: ").strip().lower()
    if answer in {"a", "all", "always"} and kind in SESSION_ALLOWABLE:
        ALWAYS_ALLOWED.add(kind)
        return True
    return answer in {"y", "yes"}


def ask_approval(item: Interrupt, ask: Callable[[str], str] = input) -> Any:
    """Answer an approval interrupt: returns {request id: allowed}. Ctrl+C/Ctrl+D denies the rest."""
    value = item.value if isinstance(item.value, dict) else {}
    if value.get("type") != "approvals":
        log.warning("Unknown interrupt %r; answering None.", item.value)
        return None
    answers: dict[str, bool] = {}
    for request in value.get("requests", []):
        try:
            answers[request["id"]] = _ask_one(value.get("agent", ""), request, ask)
        except (EOFError, KeyboardInterrupt):
            print()
            break
    return answers


TEAM_HELP = """Team commands:
  /team                 show this session's team, optional roles and other roles you can hire
  /team list            list team presets
  /team load <preset>   switch this session to a preset (resets the roster)
  /team save <name>     save the current roster as a new preset (teams/<name>.yaml)
  /team reload          re-read roles/ and teams/ after editing them
  /hire <role> ...      add roles to this session's team (names or aliases)
  /fire <role> ...      remove roles from this session's team
  /flow [mermaid]       show how work flows between the active roles
  /help                 this help"""
COMMANDS = {"team", "hire", "fire", "flow", "help"}


def is_command(text: str) -> bool:
    """Only known commands, so a message like '/etc/hosts is wrong' still goes to the team."""
    words = text[1:].split(maxsplit=1) if text.startswith("/") else []
    return bool(words) and words[0].lower() in COMMANDS


def _list_presets(current: str) -> str:
    lines = ["Team presets:"]
    for name, preset in catalog().teams.items():
        mark = "*" if name == current else " "
        lines.append(f"  {mark} {name:<12} {_short(preset.description, 90)}")
    return "\n".join(lines)


async def run_command(session: ChatSession, text: str) -> str:
    """Run a /command and return what to print."""
    cmd, *args = text[1:].split()
    cmd = cmd.lower()
    sub = args[0].lower() if args else ""
    try:
        if cmd == "help":
            return TEAM_HELP
        if cmd == "team":
            if not args:
                return await session.describe_team()
            if sub == "list":
                return _list_presets((await session.team_status())[0].name)
            if sub in {"load", "use"} and len(args) == 2:
                return await session.load_team(args[1])
            if sub == "save" and len(args) == 2:
                return await session.save_team(args[1])
            if sub == "reload":
                return await session.reload()
        if cmd in {"hire", "fire"} and args:
            action = session.hire if cmd == "hire" else session.fire
            return "\n".join([await action(name) for name in args])
        if cmd == "flow":
            team, roster = await session.team_status()
            return flow_mermaid(team, roster) if sub == "mermaid" else describe_flow(team, roster)
    except (TeamCommandError, TeamConfigError) as exc:
        return str(exc)
    return f"Usage error. {TEAM_HELP}"


def _drive(runner: asyncio.Runner, session: ChatSession, first_step) -> None:
    """Run one user request to completion, answering approval prompts on the way."""
    try:
        interrupts = runner.run(first_step)
        while interrupts:
            answers = {item.id: ask_approval(item) for item in interrupts}
            interrupts = runner.run(session.resume(answers))
    except KeyboardInterrupt:
        print("\n  [interrupted: the team stopped. Send a new message to continue.]")
    except GraphRecursionError:
        print("\n  [stopped: step limit reached. Send a new message to continue.]")
    except Exception as exc:
        log.debug("Run failed", exc_info=True)
        print(f"\n  [error] {type(exc).__name__}: {exc}\n  Send a new message to continue.")


def _configure_logging() -> None:
    logging.basicConfig(level=logging.WARNING, format="  %(message)s")
    log.setLevel(logging.DEBUG if settings.verbose else logging.INFO)


@dataclass(frozen=True)
class SessionInfo:
    thread_id: str
    updated: datetime | None = None
    messages: int = 0
    preview: str = ""


async def list_sessions(db_path: Path) -> list[SessionInfo]:
    """Saved chat sessions, most recently used first."""
    if not db_path.exists():
        return []
    sessions: list[SessionInfo] = []
    async with AsyncSqliteSaver.from_conn_string(str(db_path)) as saver:
        await saver.setup()
        # The checkpointer has no "list threads" API; root-graph checkpoints use an empty namespace.
        async with saver.conn.execute(
            "SELECT DISTINCT thread_id FROM checkpoints WHERE checkpoint_ns = ''"
        ) as cursor:
            thread_ids = [row[0] for row in await cursor.fetchall()]
        for thread_id in thread_ids:
            config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
            try:
                latest = await saver.aget_tuple(config)
            except Exception as exc:
                log.debug("Could not load session %r: %s", thread_id, exc)
                sessions.append(SessionInfo(thread_id))
                continue
            if latest is None:
                continue
            messages = latest.checkpoint.get("channel_values", {}).get("messages", [])
            first_request = next((m.text for m in messages if m.type == "human"), "")
            sessions.append(
                SessionInfo(
                    thread_id=thread_id,
                    updated=datetime.fromisoformat(latest.checkpoint["ts"]),
                    messages=len(messages),
                    preview=_short(first_request, 60),
                )
            )
    return sorted(sessions, key=lambda s: s.updated or datetime.min.replace(tzinfo=UTC), reverse=True)


def format_sessions(sessions: list[SessionInfo]) -> str:
    shown = sessions[:MAX_LISTED_SESSIONS]
    width = min(max(len(s.thread_id) for s in shown), 30)
    lines = ["Saved sessions:"]
    for i, s in enumerate(shown, start=1):
        when = s.updated.astimezone().strftime("%Y-%m-%d %H:%M") if s.updated else "?" * 16
        count = f"{s.messages} msg" + ("" if s.messages == 1 else "s")
        lines.append(f"  {i:>2}. {_short(s.thread_id, 30):<{width}}  {when}  {count:>8}  {s.preview}")
    if len(sessions) > len(shown):
        lines.append(f"  ... and {len(sessions) - len(shown)} older sessions (type the name to open one)")
    return "\n".join(lines)


DELETE_RE = re.compile(r"^(?:d|del|delete)\s+(.+)$", re.I)


@dataclass(frozen=True)
class SessionChoice:
    thread_id: str
    delete: bool = False


def _resolve_listed(token: str, sessions: list[SessionInfo]) -> str | None:
    if token.isdigit() and 1 <= int(token) <= min(len(sessions), MAX_LISTED_SESSIONS):
        return sessions[int(token) - 1].thread_id
    return None


def choose_session(sessions: list[SessionInfo], ask: Callable[[str], str] = input) -> SessionChoice:
    """Ask for a session: a listed number, a (new or existing) name, Enter for the default,
    or `d <number|name>` to delete one. Raises ValueError for an unknown session to delete."""
    if sessions:
        print(format_sessions(sessions))
        prompt = f"Session number or name ('d <number>' deletes, Enter for '{DEFAULT_THREAD}'): "
    else:
        prompt = f"Session name (press Enter for '{DEFAULT_THREAD}'): "
    raw = ask(prompt).strip()

    match = DELETE_RE.match(raw)
    if match and sessions:
        target = match.group(1).strip()
        thread_id = _resolve_listed(target, sessions)
        if thread_id is None and any(s.thread_id == target for s in sessions):
            thread_id = target
        if thread_id is None:
            raise ValueError(f"No saved session {target!r} to delete.")
        return SessionChoice(thread_id, delete=True)

    return SessionChoice(_resolve_listed(raw, sessions) or raw or DEFAULT_THREAD)


async def delete_session(db_path: Path, thread_id: str) -> int:
    """Delete all checkpoints of `thread_id` and compact the file. Returns bytes freed."""
    size_before = db_path.stat().st_size
    async with AsyncSqliteSaver.from_conn_string(str(db_path)) as saver:
        await saver.adelete_thread(thread_id)
        await saver.conn.commit()
        await saver.conn.execute("VACUUM")  # deleted rows only free space after VACUUM
    return max(size_before - db_path.stat().st_size, 0)


def _confirm(question: str) -> bool:
    flush_typeahead()
    return input(f"{question} [y/N]: ").strip().lower() in {"y", "yes"}


def pick_session(runner: asyncio.Runner) -> str:
    """Startup prompt loop; returns the session to open. Raises EOFError/KeyboardInterrupt to quit."""
    while True:
        try:
            sessions = runner.run(list_sessions(settings.db_path))
        except Exception as exc:
            log.warning("Could not list saved sessions: %s", exc)
            sessions = []
        try:
            choice = choose_session(sessions)
        except ValueError as exc:
            print(f"  {exc}\n")
            continue
        if not choice.delete:
            return choice.thread_id

        info = next(s for s in sessions if s.thread_id == choice.thread_id)
        count = f"{info.messages} message" + ("" if info.messages == 1 else "s")
        question = f"  Delete session '{info.thread_id}' ({count})? This cannot be undone."
        if _confirm(question):
            try:
                freed = runner.run(delete_session(settings.db_path, info.thread_id))
                print(f"  Deleted '{info.thread_id}' (freed {freed / 1_048_576:.1f} MB).\n")
            except Exception as exc:
                print(f"  Could not delete '{info.thread_id}': {type(exc).__name__}: {exc}\n")
        else:
            print("  Not deleted.\n")


def run() -> int:
    _configure_logging()
    if not settings.openrouter_api_key:
        print("OPENROUTER_API_KEY is not set. Add it to .env or export it in your shell.")
        return 1

    # Boots while you pick a session; stopped on every exit path below.
    searxng_service.start_in_background()
    try:
        return _run_chat()
    finally:
        searxng_service.stop()


def _run_chat() -> int:
    with asyncio.Runner() as runner:
        try:
            thread_id = pick_session(runner)
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

        try:
            session = runner.run(ChatSession.open(thread_id))
        except KeyboardInterrupt:
            return 130
        except Exception as exc:
            print(f"Startup failed: {type(exc).__name__}: {exc}")
            return 1

        try:
            count, pending = runner.run(session.status())
            if count:
                print(f"\nResumed session '{thread_id}' ({count} saved messages).")
            else:
                print(f"\nStarted new session '{thread_id}'.")
            if pending:
                print("A previous run is waiting for your approval.")
                _drive(runner, session, session.resume({i.id: ask_approval(i) for i in pending}))

            team, roster = runner.run(session.team_status())
            mentions = ", ".join(f"@{name}" for name in roster)
            print(f"CrewForge: team '{team.name}' ready. Address a role with {mentions}.")
            others = [name for name in catalog().teams if name != team.name]
            hint = f" Other presets: {', '.join(others)} (/team load <preset>)." if others else ""
            print(f"/help shows team commands (hire, fire, flow).{hint} Type 'exit' to quit.")
            if sys.stdin.isatty():
                print("Pasted text stays one message; Esc then Enter (or Alt+Enter) adds a new line.\n")
            reader = MessageReader()
            while True:
                try:
                    user_input = runner.run(reader.read("YOU (vibecoder): ")).strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    break
                if user_input.lower() in {"exit", "quit"}:
                    break
                if is_command(user_input):
                    try:
                        print(runner.run(run_command(session, user_input)) + "\n")
                    except KeyboardInterrupt:
                        print()
                    except Exception as exc:
                        log.debug("Command failed", exc_info=True)
                        print(f"  [error] {type(exc).__name__}: {exc}\n")
                elif user_input:
                    _drive(runner, session, session.send(user_input))
        finally:
            runner.run(session.close())
    return 0


def main() -> None:
    raise SystemExit(run())
