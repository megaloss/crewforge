# my-langgraph-app: multi-agent dev team

A CLI chat with an app-dev "team" built on [LangGraph](https://langchain-ai.github.io/langgraph/):

| Role | Does |
| --- | --- |
| `designer` (optional) | Turns the idea into a product spec, asks you about missing details; hands off with `HANDOFF: ARCHITECT`. |
| `system_architect` | Designs the solution without assumptions; hands off with `HANDOFF: CODER`, or sends questions/push-back back with `HANDOFF: DESIGNER`. |
| `coder` | Writes files in `workspace/` and runs checks in a Podman sandbox. |
| `code_reviewer` | Reviews and tests the code; ends with `VERDICT: PASS / FIX_CODER / FIX_ARCH`. |
| `cybersec` | Security review; same verdict format. |

A supervisor routes the work:

```
user ─► (LLM router or @mention) ─► designer ─HANDOFF─► architect ─HANDOFF─► coder ─wrote files─► code_reviewer ─PASS─► cybersec ─PASS─► done
                                       ▲                  │  ▲                ▲                       │                    │
                                       └─── questions/ ───┘  └──── FIX_ARCH ──┴─────── FIX_CODER ─────┴────────────────────┘
                                            push-back
```

- New ideas start at the designer (or the architect if the designer is disabled).
- The architect never assumes: open questions or push-back go to the designer, or to you when there is no
  designer or after `MAX_DESIGN_ROUNDS` round trips. The designer asks you when it needs a product decision.
- An agent that ends without a handoff (e.g. it asked you questions) returns control to you.
- The loop stops after `MAX_REVISIONS` fix cycles or `MAX_TURNS_PER_USER_MESSAGE` agent turns.

Each agent runs its tool loop privately; only its final reply goes into the shared conversation.

When an agent runs out of tool steps (`MAX_TOOL_STEPS`), it posts a `PROGRESS (incomplete)` note to the
chat (Done / Findings with file:line / Changed / Next) followed by an exact tool log of the files it read,
searched and wrote. Unfinished work is never passed down the pipeline; control returns to you. Type
`continue` (or `go on`, `resume`, optionally with extra instructions) or `@<role> ...` to resume: the agent
is told which files it already read and starts at the Next list.
The exact behaviour of each role lives in its prompt in `skills/`.

## Setup

Requirements: [uv](https://docs.astral.sh/uv/), Python 3.12, rootless [Podman](https://podman.io/), an [OpenRouter](https://openrouter.ai/) API key.

```bash
uv sync
echo 'OPENROUTER_API_KEY=sk-or-...' > .env
uv run devteam          # or: uv run python app.py
```

Chat history is stored per session name in `chat_history.sqlite`. At startup the saved sessions are listed
(newest first, with last-used time, message count and first request); pick one by number, type a name to
resume or start a session, or press Enter for the default. `d <number>` (or `delete <name>`) deletes a
session after confirmation and compacts the database file.
Talk to a role directly with `@designer`, `@architect`, `@coder`, `@reviewer` or `@security`
(full role names work too).
Pasted multi-line text is sent as one message when you press Enter; Esc then Enter (or Alt+Enter) adds a
new line while typing, and the up arrow recalls earlier messages. Keystrokes typed while the team is
working are discarded before any y/N approval prompt, so they can't answer it by accident.
Ctrl+C stops the current run; Ctrl+C or Ctrl+D at the prompt quits.

## Workspace tools

Agents work on `workspace/` through `list_files`, `search_files` (regex search returning `path:line: text`),
`read_file`, `write_file` and `run_in_podman`. Everything an agent reads is sent to the LLM provider, so
`read_file` and `search_files` refuse `.env*` (except `.env.example`), `*.pem` and `*.key` files.

## Web search

`designer`, `system_architect` and `cybersec` can call `web_search` for facts that may be newer than the
model's training (current versions, CVEs, API deprecations). Results are marked as untrusted content and
say which engine answered. The coder and reviewer have no web access.

Engines:

- **SearXNG** (default, free): a local metasearch instance in Podman, bound to `127.0.0.1` only.
  Returns the top results as title, URL, date and snippet, with no extra LLM call. The app starts it in
  the background at launch (a search made while it is still booting waits for it) and stops it on exit,
  unless another running app window still uses it. Set `SEARXNG_MANAGE=0` to manage it yourself:

  ```bash
  scripts/searxng.sh start     # also: stop | restart | status | logs
  ```

- **OpenRouter** (fallback): one capped search through OpenRouter's web search (Exa for these models,
  about $0.007 per search plus a small summary call). Used automatically when SearXNG is down, times out
  or returns nothing (e.g. its upstream engines are rate-limited); a one-time warning tells you.

Limits:

- `WEB_SEARCH=ask` (default) asks you before each search; answer `a` to allow all searches for the rest of
  the CLI session. `on` allows without asking, `off` removes the tool.
- At most `WEB_SEARCH_MAX_PER_TURN` searches per agent turn, `WEB_SEARCH_MAX_RESULTS` results each.
- All approvals for one agent step (searches and sandbox network) are asked together before any tool
  runs, so an approved command or search never runs twice.

## Sandbox

`run_in_podman` runs commands in `PODMAN_IMAGE` with the workspace mounted at `/workspace`. The container:

- runs as your user (`--userns=keep-id`), with all capabilities dropped and a read-only root filesystem;
- has no network unless allowed (see `SANDBOX_NETWORK`);
- activates a persistent virtualenv at `workspace/.sandbox-venv`, so dependencies installed once
  (with network) stay available for later offline test runs;
- is killed when it exceeds `PODMAN_TIMEOUT_SEC`.

## Configuration

All settings can be put in `.env` or exported.

| Variable | Default | Meaning |
| --- | --- | --- |
| `OPENROUTER_API_KEY` | (required) | OpenRouter API key. |
| `SUPERVISOR_MODEL` | `mistralai/mistral-5-nano` | Router model. |
| `<AGENT>_MODEL` | see `devteam/config.py` | Per-agent model, e.g. `DESIGNER_MODEL`, `CODER_MODEL`, `SYSTEM_ARCHITECT_MODEL`. |
| `LLM_TIMEOUT_SEC` / `LLM_MAX_RETRIES` | `45` / `2` | Per LLM call. |
| `SANDBOX_NETWORK` | `ask` | `off`: never; `ask`: prompt you per command; `on`: allow when requested. |
| `WEB_SEARCH` | `ask` | `off`: no web search tool; `ask`: prompt you per search; `on`: allow. |
| `WEB_SEARCH_MAX_PER_TURN` / `WEB_SEARCH_MAX_RESULTS` | `3` / `3` | Search caps. |
| `WEB_SEARCH_ENGINE` | `searxng` | Primary engine: `searxng` or `openrouter`. |
| `WEB_SEARCH_FALLBACK` | `openrouter` | Engine used when the primary fails; `none` disables failover. |
| `SEARXNG_URL` / `SEARXNG_TIMEOUT_SEC` | `http://127.0.0.1:8888` / `10` | Local SearXNG instance. |
| `SEARXNG_MANAGE` | `1` | Start SearXNG with the app and stop it on exit (only for a local `SEARXNG_URL`). |
| `WEB_SEARCH_MODEL` | `mistralai/mistral-5-nano` | Model that runs the OpenRouter search and summarizes the results. |
| `PODMAN_IMAGE` | `python:3.12-slim` | Sandbox image (a prebuilt image with your test deps also works). |
| `PODMAN_TIMEOUT_SEC` | `60` | Sandbox command timeout. |
| `SANDBOX_USERNS` | `keep-id` | Podman user namespace; set empty for rootful Podman. |
| `SANDBOX_VENV` | `/workspace/.sandbox-venv` | Persistent venv path in the container; empty disables it. |
| `ENABLE_DESIGNER` | `1` | `0` removes the designer; new ideas and the architect's questions then go to the architect / you. |
| `MAX_TURNS_PER_USER_MESSAGE` | `12` | Agent turns per user message. |
| `MAX_REVISIONS` | `3` | Fix cycles before handing back to you. |
| `MAX_DESIGN_ROUNDS` | `2` | Architect → designer round trips per message before the questions go to you. |
| `MAX_TOOL_STEPS` | `15` | Tool rounds per agent turn; the agent is warned 2 rounds before the end, then must summarize. |
| `<AGENT>_MAX_TOOL_STEPS` | `MAX_TOOL_STEPS` | Per-role tool rounds, e.g. `CODER_MAX_TOOL_STEPS=25`. |
| `MAX_CONTEXT_TOKENS` | `24000` | Approximate history budget sent to each agent. |
| `WORKSPACE_DIR`, `SKILLS_DIR`, `CHAT_DB_PATH` | project folders | Paths. |
| `VERBOSE` | `0` | `1` shows routing reasons and tool results. |

MCP servers are configured in `MCP_SERVERS` in `devteam/config.py` and assigned to agents via `mcp_servers`.

## Development

```bash
uv run pytest
uv run ruff check .
```

Code layout in `devteam/`: `config.py` (settings, agents), `tools.py` (workspace tools, sandbox),
`context.py` (per-agent history), `agents.py`, `supervisor.py`, `graph.py`, `cli.py`.
Agent prompts are in `skills/`.
