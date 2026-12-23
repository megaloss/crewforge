"""Runtime configuration.

`.env` is loaded before any setting is read, so every value below can be set there.
"""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

NETWORK_MODES = ("off", "ask", "on")
SEARCH_ENGINES = ("searxng", "openrouter")
FINISH = "FINISH"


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
    skills_dir: Path = PROJECT_ROOT / "skills"
    db_path: Path = PROJECT_ROOT / "chat_history.sqlite"
    verbose: bool = False

    supervisor_model: str = "mistralai/mistral-5-nano"
    enable_designer: bool = True
    max_turns_per_user_message: int = 12
    max_revisions: int = 3
    max_design_rounds: int = 2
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

    web_search: str = "ask"
    web_search_engine: str = "searxng"
    web_search_fallback: str = "openrouter"
    searxng_url: str = "http://127.0.0.1:8888"
    searxng_timeout_sec: int = 10
    searxng_manage: bool = True
    web_search_model: str = "mistralai/mistral-5-nano"
    web_search_max_results: int = 3
    web_search_max_per_turn: int = 3

    @property
    def recursion_limit(self) -> int:
        # Each agent turn costs 2 parent steps (supervisor + agent); leave headroom.
        return 2 * self.max_turns_per_user_message + 5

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
        return cls(
            openrouter_api_key=os.getenv("OPENROUTER_API_KEY", "").strip() or None,
            openrouter_base_url=_env_str("OPENROUTER_BASE_URL", d.openrouter_base_url),
            llm_timeout_sec=_env_int("LLM_TIMEOUT_SEC", d.llm_timeout_sec),
            llm_max_retries=_env_int("LLM_MAX_RETRIES", d.llm_max_retries),
            workspace_dir=_env_path("WORKSPACE_DIR", d.workspace_dir),
            skills_dir=_env_path("SKILLS_DIR", d.skills_dir),
            db_path=_env_path("CHAT_DB_PATH", d.db_path),
            verbose=os.getenv("VERBOSE", "0") == "1",
            supervisor_model=_env_str("SUPERVISOR_MODEL", d.supervisor_model),
            enable_designer=_env_bool("ENABLE_DESIGNER", d.enable_designer),
            max_turns_per_user_message=_env_int("MAX_TURNS_PER_USER_MESSAGE", d.max_turns_per_user_message),
            max_revisions=_env_int("MAX_REVISIONS", d.max_revisions),
            max_design_rounds=_env_int("MAX_DESIGN_ROUNDS", d.max_design_rounds),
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
            web_search=web_search,
            web_search_engine=engine,
            web_search_fallback=fallback,
            searxng_url=_env_str("SEARXNG_URL", d.searxng_url).rstrip("/"),
            searxng_timeout_sec=_env_int("SEARXNG_TIMEOUT_SEC", d.searxng_timeout_sec),
            searxng_manage=_env_bool("SEARXNG_MANAGE", d.searxng_manage),
            web_search_model=_env_str("WEB_SEARCH_MODEL", d.web_search_model),
            web_search_max_results=_env_int("WEB_SEARCH_MAX_RESULTS", d.web_search_max_results),
            web_search_max_per_turn=_env_int("WEB_SEARCH_MAX_PER_TURN", d.web_search_max_per_turn),
        )


settings = Settings.from_env()


# ---------------------------------------------------------------------------
# MCP servers. Agents reference them by key in `AgentConfig.mcp_servers`.
# ---------------------------------------------------------------------------
MCP_SERVERS: dict[str, dict] = {
    # "domain_knowledge": {
    #     "transport": "http",
    #     "url": "https://docs.langchain.com/mcp",  # Replace with your domain MCP URL
    # },
    # "repo_tools": {
    #     "transport": "stdio",
    #     "command": "python",
    #     "args": ["path/to/repo_mcp_server.py"],
    # },
}


@dataclass(frozen=True)
class AgentConfig:
    name: str
    model: str
    temperature: float
    skill_file: str
    description: str  # shown to the router LLM
    mcp_servers: tuple[str, ...] = ()
    local_tools: tuple[str, ...] = ()
    max_tool_steps: int = 15

    @property
    def skill_path(self) -> Path:
        return settings.skills_dir / self.skill_file


def _agent(
    name: str, model: str, temperature: float, skill_file: str, max_tool_steps: int | None = None, **kwargs
) -> AgentConfig:
    # Per-agent env overrides, e.g. CODER_MODEL=mistralai/mistral-5-large, CODER_MAX_TOOL_STEPS=25.
    # Without a per-agent value, MAX_TOOL_STEPS applies.
    return AgentConfig(
        name=name,
        model=_env_str(f"{name.upper()}_MODEL", model),
        temperature=temperature,
        skill_file=skill_file,
        max_tool_steps=_env_int(f"{name.upper()}_MAX_TOOL_STEPS", max_tool_steps or settings.max_tool_steps),
        **kwargs,
    )


DESIGNER = _agent(
    "designer", "mistralai/mistral-5-nano", 0.3, "designer.md",
    description="turns the user's idea into a product spec (features, user flows, screens, data); "
    "asks the user when product details are missing.",
    local_tools=("list_files", "search_files", "read_file", "web_search"),
)

AGENTS: dict[str, AgentConfig] = {
    a.name: a
    for a in (
        *((DESIGNER,) if settings.enable_designer else ()),
        _agent(
            "system_architect", "mistralai/mistral-5-nano", 0.2, "architect.md",
            description="designs the technical architecture, answers technical design questions; "
            "never assumes, sends open questions or push-back back up the pipeline.",
            mcp_servers=("domain_knowledge",),
            local_tools=("list_files", "search_files", "read_file", "web_search"),
        ),
        _agent(
            "coder", "mistralai/mistral-5-flash", 0.2, "coder.md",
            description="writes or updates the actual code.",
            local_tools=("list_files", "search_files", "read_file", "write_file", "run_in_podman"),
        ),
        _agent(
            "cybersec", "mistralai/mistral-5-nano", 0.1, "cybersec.md",
            description="checks designs/code for security vulnerabilities.",
            local_tools=("list_files", "search_files", "read_file", "web_search"),
        ),
        _agent(
            "code_reviewer", "mistralai/mistral-5-flash", 0.1, "code_reviewer.md",
            description="checks code for bugs, edge cases, and maintainability.",
            local_tools=("list_files", "search_files", "read_file", "run_in_podman"),
        ),
    )
}
