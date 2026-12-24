"""Runtime configuration. Roles and team presets live in `roles/` and `teams/` (see crewforge/team.py).

`.env` is loaded before any setting is read, so every value below can be set there.
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

NETWORK_MODES = ("off", "ask", "on")
# Remote commands are always approved one by one; there is no "on".
REMOTE_MODES = ("off", "ask")
SEARCH_ENGINES = ("searxng", "openrouter")
FINISH = "FINISH"

TARGET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
# user@host or an ~/.ssh/config alias; no leading "-" so it can never be read as an ssh/rsync option.
TARGET_HOST_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.@-]*$")
TARGET_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]*$")


@dataclass(frozen=True)
class RemoteTarget:
    name: str
    host: str
    path: str

    def __str__(self) -> str:
        return f"{self.host}:{self.path}"


def parse_remote_targets(raw: str) -> dict[str, RemoteTarget]:
    """`staging=deploy@10.0.0.5:/srv/app,prod=prod-alias:/srv/app` -> {name: RemoteTarget}."""
    targets: dict[str, RemoteTarget] = {}
    for item in filter(None, re.split(r"[,\s]+", raw.strip())):
        name, eq, rest = item.partition("=")
        host, colon, path = rest.partition(":")
        problem = (
            "expected name=host:/absolute/path" if not (eq and colon)
            else f"bad name {name!r} (lowercase letters, digits, - and _)" if not TARGET_NAME_RE.match(name)
            else f"bad host {host!r}" if not TARGET_HOST_RE.match(host)
            else f"bad path {path!r} (absolute, letters, digits, . _ - /)" if not TARGET_PATH_RE.match(path)
            else f"duplicate target {name!r}" if name in targets
            else ""
        )
        if problem:
            raise ValueError(f"REMOTE_TARGETS: {item!r}: {problem}")
        targets[name] = RemoteTarget(name, host, path.rstrip("/") or "/")
    return targets


def _env_str(name: str, default: str) -> str:
    value = os.getenv(name, "").strip()
    return value or default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean (1/0, true/false), got {raw!r}")


def _env_path(name: str, default: Path) -> Path:
    raw = os.getenv(name, "").strip()
    return Path(raw).expanduser().resolve() if raw else default


@dataclass
class Settings:
    openrouter_api_key: str | None = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    llm_timeout_sec: int = 45
    llm_max_retries: int = 2

    workspace_dir: Path = PROJECT_ROOT / "workspace"
    roles_dir: Path = PROJECT_ROOT / "roles"
    teams_dir: Path = PROJECT_ROOT / "teams"
    team: str = "app"
    db_path: Path = PROJECT_ROOT / "chat_history.sqlite"
    verbose: bool = False

    supervisor_model: str = "mistralai/mistral-5-nano"
    max_turns_per_user_message: int = 12
    max_tool_steps: int = 15
    max_context_tokens: int = 24_000
    router_history_messages: int = 12

    max_read_chars: int = 20_000
    max_tool_output_chars: int = 6_000
    max_list_files: int = 500

    podman_image: str = "python:3.12-slim"
    podman_timeout_sec: int = 60
    sandbox_network: str = "ask"
    sandbox_userns: str = "keep-id"
    sandbox_venv: str = "/workspace/.sandbox-venv"
    sandbox_profiles_file: Path = PROJECT_ROOT / "sandbox" / "profiles.yaml"

    web_search: str = "ask"
    web_search_engine: str = "searxng"
    web_search_fallback: str = "openrouter"
    searxng_url: str = "http://127.0.0.1:8888"
    searxng_timeout_sec: int = 10
    searxng_manage: bool = True
    web_search_model: str = "mistralai/mistral-5-nano"
    web_search_max_results: int = 3
    web_search_max_per_turn: int = 3

    image_gen: str = "ask"
    image_model: str = "bytedance-seed/seedream-5-0-flash"
    image_gen_max_per_turn: int = 4
    image_timeout_sec: int = 180
    view_image_max_per_turn: int = 8

    mcp_writes: str = "ask"

    external_agent: str = "ask"
    external_agent_cmd: str = "agy --mode plan --output-format json --print-timeout 5m -p"
    external_agent_timeout_sec: int = 360
    external_agent_max_per_turn: int = 2

    remote_exec: str = "ask"
    remote_targets: dict[str, RemoteTarget] = field(default_factory=dict)
    remote_timeout_sec: int = 600
    remote_exec_max_per_turn: int = 15
    remote_audit_log: Path = PROJECT_ROOT / "remote_audit.log"

    @classmethod
    def from_env(cls) -> "Settings":
        d = cls()
        network = _env_str("SANDBOX_NETWORK", d.sandbox_network).lower()
        if network not in NETWORK_MODES:
            raise ValueError(f"SANDBOX_NETWORK must be one of {NETWORK_MODES}, got {network!r}")
        web_search = _env_str("WEB_SEARCH", d.web_search).lower()
        if web_search not in NETWORK_MODES:
            raise ValueError(f"WEB_SEARCH must be one of {NETWORK_MODES}, got {web_search!r}")
        engine = _env_str("WEB_SEARCH_ENGINE", d.web_search_engine).lower()
        if engine not in SEARCH_ENGINES:
            raise ValueError(f"WEB_SEARCH_ENGINE must be one of {SEARCH_ENGINES}, got {engine!r}")
        fallback = _env_str("WEB_SEARCH_FALLBACK", d.web_search_fallback).lower()
        fallbacks = (*SEARCH_ENGINES, "none")
        if fallback not in fallbacks:
            raise ValueError(f"WEB_SEARCH_FALLBACK must be one of {fallbacks}, got {fallback!r}")
        image_gen = _env_str("IMAGE_GEN", d.image_gen).lower()
        if image_gen not in NETWORK_MODES:
            raise ValueError(f"IMAGE_GEN must be one of {NETWORK_MODES}, got {image_gen!r}")
        mcp_writes = _env_str("MCP_WRITES", d.mcp_writes).lower()
        if mcp_writes not in NETWORK_MODES:
            raise ValueError(f"MCP_WRITES must be one of {NETWORK_MODES}, got {mcp_writes!r}")
        external_agent = _env_str("EXTERNAL_AGENT", d.external_agent).lower()
        if external_agent not in NETWORK_MODES:
            raise ValueError(f"EXTERNAL_AGENT must be one of {NETWORK_MODES}, got {external_agent!r}")
        remote_exec = _env_str("REMOTE_EXEC", d.remote_exec).lower()
        if remote_exec not in REMOTE_MODES:
            raise ValueError(f"REMOTE_EXEC must be one of {REMOTE_MODES}, got {remote_exec!r}")
        return cls(
            openrouter_api_key=os.getenv("OPENROUTER_API_KEY", "").strip() or None,
            openrouter_base_url=_env_str("OPENROUTER_BASE_URL", d.openrouter_base_url),
            llm_timeout_sec=_env_int("LLM_TIMEOUT_SEC", d.llm_timeout_sec),
            llm_max_retries=_env_int("LLM_MAX_RETRIES", d.llm_max_retries),
            workspace_dir=_env_path("WORKSPACE_DIR", d.workspace_dir),
            roles_dir=_env_path("ROLES_DIR", d.roles_dir),
            teams_dir=_env_path("TEAMS_DIR", d.teams_dir),
            team=_env_str("TEAM", d.team),
            db_path=_env_path("CHAT_DB_PATH", d.db_path),
            verbose=os.getenv("VERBOSE", "0") == "1",
            supervisor_model=_env_str("SUPERVISOR_MODEL", d.supervisor_model),
            max_turns_per_user_message=_env_int("MAX_TURNS_PER_USER_MESSAGE", d.max_turns_per_user_message),
            max_tool_steps=_env_int("MAX_TOOL_STEPS", d.max_tool_steps),
            max_context_tokens=_env_int("MAX_CONTEXT_TOKENS", d.max_context_tokens),
            router_history_messages=_env_int("ROUTER_HISTORY_MESSAGES", d.router_history_messages),
            max_read_chars=_env_int("MAX_READ_CHARS", d.max_read_chars),
            max_tool_output_chars=_env_int("MAX_TOOL_OUTPUT_CHARS", d.max_tool_output_chars),
            max_list_files=_env_int("MAX_LIST_FILES", d.max_list_files),
            podman_image=_env_str("PODMAN_IMAGE", d.podman_image),
            podman_timeout_sec=_env_int("PODMAN_TIMEOUT_SEC", d.podman_timeout_sec),
            sandbox_network=network,
            sandbox_userns=os.getenv("SANDBOX_USERNS", d.sandbox_userns).strip(),
            sandbox_venv=os.getenv("SANDBOX_VENV", d.sandbox_venv).strip(),
            sandbox_profiles_file=_env_path("SANDBOX_PROFILES", d.sandbox_profiles_file),
            web_search=web_search,
            web_search_engine=engine,
            web_search_fallback=fallback,
            searxng_url=_env_str("SEARXNG_URL", d.searxng_url).rstrip("/"),
            searxng_timeout_sec=_env_int("SEARXNG_TIMEOUT_SEC", d.searxng_timeout_sec),
            searxng_manage=_env_bool("SEARXNG_MANAGE", d.searxng_manage),
            web_search_model=_env_str("WEB_SEARCH_MODEL", d.web_search_model),
            web_search_max_results=_env_int("WEB_SEARCH_MAX_RESULTS", d.web_search_max_results),
            web_search_max_per_turn=_env_int("WEB_SEARCH_MAX_PER_TURN", d.web_search_max_per_turn),
            image_gen=image_gen,
            image_model=_env_str("IMAGE_MODEL", d.image_model),
            image_gen_max_per_turn=_env_int("IMAGE_GEN_MAX_PER_TURN", d.image_gen_max_per_turn),
            image_timeout_sec=_env_int("IMAGE_TIMEOUT_SEC", d.image_timeout_sec),
            view_image_max_per_turn=_env_int("VIEW_IMAGE_MAX_PER_TURN", d.view_image_max_per_turn),
            mcp_writes=mcp_writes,
            external_agent=external_agent,
            external_agent_cmd=os.getenv("EXTERNAL_AGENT_CMD", d.external_agent_cmd).strip(),
            external_agent_timeout_sec=_env_int("EXTERNAL_AGENT_TIMEOUT_SEC", d.external_agent_timeout_sec),
            external_agent_max_per_turn=_env_int(
                "EXTERNAL_AGENT_MAX_PER_TURN", d.external_agent_max_per_turn
            ),
            remote_exec=remote_exec,
            remote_targets=parse_remote_targets(os.getenv("REMOTE_TARGETS", "")),
            remote_timeout_sec=_env_int("REMOTE_TIMEOUT_SEC", d.remote_timeout_sec),
            remote_exec_max_per_turn=_env_int("REMOTE_EXEC_MAX_PER_TURN", d.remote_exec_max_per_turn),
            remote_audit_log=_env_path("REMOTE_AUDIT_LOG", d.remote_audit_log),
        )


settings = Settings.from_env()


# ---------------------------------------------------------------------------
# MCP servers. Roles reference them by key in their `mcp_servers` front matter:
# `domain_knowledge` (system_architect, devops_architect) and `git` (release_manager).
# Tools that are not read-only (MCP readOnlyHint) need approval per MCP_WRITES.
# ---------------------------------------------------------------------------
MCP_SERVERS: dict[str, dict] = {
    # "domain_knowledge": {
    #     "transport": "http",
    #     "url": "https://docs.langchain.com/mcp",  # Replace with your domain MCP URL
    # },
    # "git": {
    #     "transport": "stdio",
    #     "command": "uvx",
    #     "args": ["mcp-server-git", "--repository", "workspace"],
    # },
    "git": {
      "type": "http",
      "url": "https://api.githubcopilot.com/mcp/"
    },
}
