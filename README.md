# CrewForge

Forge AI crews for any job. CrewForge is a CLI chat with a configurable team of AI agents built on
[LangGraph](https://langchain-ai.github.io/langgraph/). Roles and team flows are defined in files, not
code, and each chat session can hire and fire roles.

- **Roles** (`roles/<name>.md`): everyone who can be hired. YAML front matter (model, tools, aliases, ...)
  followed by the role's prompt.
- **Team presets** (`teams/<name>.yaml`): who starts on the team, optional roles, and the flow between
  them. Presets: `app` (default, the original app-dev team), `game` (online multiplayer game),
  `game_offline` (offline single-player game) and `devops` (platform/Kubernetes).
- **Session roster**: the roles active in a chat session. Stored with the session, so `/hire` and `/fire`
  only affect that session and survive restarts.

### Presets

`app` (default):

| Role | Does |
| --- | --- |
| `designer` | Turns the idea into a product spec, asks you about missing details. |
| `system_architect` | Designs the solution without assumptions; sends questions/push-back to the designer. |
| `coder` | Writes files in `workspace/` and runs checks in a Podman sandbox. |
| `code_reviewer` | Reviews and tests the code. |
| `cybersec` | Security review. |

```text
you: new idea or @role
  |
  v
designer <----------------+
  | SPEC_READY            | QUESTIONS
  v                       |
system_architect ---------+
  | READY             ^ FIX_ARCH
  v                   |
coder <-FIX_CODER-+   |
  | files written |   |
  v               |   |
code_reviewer ----+---+ (revision loop)
  | PASS          |   |
  v               |   |
cybersec ---------+---+
  | PASS
  v
you
```

`game` (online multiplayer): `game_designer` (game design doc, multiplayer modes, asset list) →
`game_architect` (authoritative server, netcode, protocol) → `game_artist` (style guide, generated and
edited sprites, asset manifest; only on `ART_NEEDED`) ⇄ `art_reviewer` (looks at the art, sends `FIX_ART`
requests back, at most `art` loop rounds) → `coder` → `code_reviewer` → `game_security` (cheating, server
authority, rate limits) → `playtester` (headless bots and simulated clients). `devops` (packaging and
deployment) is optional: `/hire devops`; so is `deployer` (see below). Playtest failures loop back to the
coder, artist or designer.
The game team allows 18 agent turns per message (`max_turns`).

`game_offline` (offline single-player): `game_designer` → `engine_architect` (game loop, scenes, data-driven
content, save/load, packaging) → `game_artist` ⇄ `art_reviewer` → `coder` → `code_reviewer` → `playtester`
(scripted headless play, save/load, every level finishable). No security role. Optional, `/hire` when
needed: `level_designer` (levels as data, checks they can be finished), `sound_designer` (synthesized SFX
and music loops), `narrative_designer` (story and dialogue as data), `game_release` (versioned builds and
itch.io packages). Playtest failures loop back to the coder, artist, level designer or designer.

`devops` (platform): `devops_architect` (designs from the organization's standards, read through the
`domain_knowledge` MCP server) → `k8s_engineer` (Kustomize/Helm manifests with secure defaults, validated
offline with kustomize/helm/kubeconform) → `cybersec` (includes infrastructure checks) → `tech_writer`
(README, runbooks, ADRs, CHANGELOG) → `release_manager` (branches, Conventional Commits, tags and pull
requests through the `git` MCP server). Security findings loop back to the engineer or architect.
Optional: `deployer` applies a release through an admin host (dry run first, then apply and rollout checks).

`app`, `game` and `devops` list `deployer` as optional. It has no flow entry, so it never runs as part of
a pipeline: `/hire deployer` and call it with `@ship` when the work is ready (see
[Remote deploy](#remote-deploy)).

### How the flow works

- An `@mention` or an LLM router picks who handles a user message; the router sends new ideas to the
  first `entry` role on the team and only sees active roles.
- Each role ends with one `OUTCOME: <NAME>` line. The allowed outcomes and where they go are generated
  from the team flow and the current roster and appended to the role's prompt, so role prompts never
  hard-code who comes next.
- Targets can be fallback lists (`to: [game_artist, coder]`): the first role on the team wins. Firing a role
  reroutes around it; when no listed role is on the team, control returns to you.
- `files_written` routes a role that wrote files without an outcome (the coder). `default` applies when
  there is no outcome; `no_outcome` tells the role when it may end without one.
- Outcomes with a `loop` (e.g. `revision`, `design`) are capped per user message by the team's `loops`;
  at the cap control returns to you. The run also stops after the team's `max_turns` agent turns
  (default `MAX_TURNS_PER_USER_MESSAGE`).
- A hired role without a flow entry in the team is a consultant: it answers when addressed, then hands
  back to you. `deployer` is meant to be used this way: `/hire deployer`, then `@ship deploy to staging`
  when the work is done (see [Remote deploy](#remote-deploy)).

Each agent runs its tool loop privately; only its final reply goes into the shared conversation.

When an agent runs out of tool steps (`MAX_TOOL_STEPS`), it posts a `PROGRESS (incomplete)` note to the
chat (Done / Findings with file:line / Changed / Next) followed by an exact tool log of the files it read,
searched and wrote. Unfinished work is never passed down the pipeline; control returns to you. Type
`continue` (or `go on`, `resume`, optionally with extra instructions) or `@<role> ...` to resume: the agent
is told which files it already read and starts at the Next list.

### Team commands

| Command | Does |
| --- | --- |
| `/team` | Show the session's team, optional roles and other roles you can hire. |
| `/team list` | List presets. |
| `/team load <preset>` | Switch this session to a preset (resets the roster and loop counters). |
| `/hire <role> ...` / `/fire <role> ...` | Add/remove roles for this session (names or aliases). |
| `/flow` / `/flow mermaid` | Show the effective flow of the active roles (text or Mermaid). |
| `/team save <name>` | Save the current roster as a new preset `teams/<name>.yaml` and use it. |
| `/team reload` | Re-read `roles/` and `teams/` after editing them; errors keep the old config. |

### Adding roles and teams

A role file, e.g. `roles/narrative_designer.md` (the file name is the role name):

```markdown
---
description: writes story, quests and dialogue.   # shown to the router and in /team
model: mistralai/mistral-5-nano
temperature: 0.4                                    # default 0.2
tools: [list_files, search_files, read_file, write_file]   # also run_in_podman, web_search, view_image, generate_image, consult_external, remote_upload, remote_exec
mcp_servers: []                                     # keys of MCP_SERVERS in crewforge/config.py
max_tool_steps: 20                                  # default MAX_TOOL_STEPS
sandbox_profiles: [python]                          # run_in_podman profiles, first is the default
aliases: [story, writer]                            # @story works too
---
You are a Narrative Designer...
```

A flow entry in a team file:

```yaml
flow:
  narrative_designer:
    outcomes:
      STORY_READY: {to: [game_architect, coder], when: the story fits the game design}
      QUESTIONS: {to: [game_designer, user], loop: design, when: you have open questions}
    no_outcome: you only answered a question
```

Copy a preset to start a new team. All role and team files are validated at startup and on
`/team reload`; every problem (unknown roles, tools or loops, typos in keys) is reported at once.

## Setup

Requirements: [uv](https://docs.astral.sh/uv/), Python 3.12, rootless [Podman](https://podman.io/), an [OpenRouter](https://openrouter.ai/) API key.

```bash
uv sync
echo 'OPENROUTER_API_KEY=sk-or-...' > .env
uv run crewforge          # or: uv run python app.py
```

Chat history is stored per session name in `chat_history.sqlite`. At startup the saved sessions are listed
(newest first, with last-used time, message count and first request); pick one by number, type a name to
resume or start a session, or press Enter for the default. `d <number>` (or `delete <name>`) deletes a
session after confirmation and compacts the database file.
Talk to a role directly with `@<role>` or an alias from its front matter (e.g. `@architect`, `@reviewer`,
`@security`, `@qa`); a shared alias picks the role on the current team. New sessions use the `TEAM`
preset (default `app`); type `/team load game` to switch.
Pasted multi-line text is sent as one message when you press Enter; Esc then Enter (or Alt+Enter) adds a
new line while typing, and the up arrow recalls earlier messages. Keystrokes typed while the team is
working are discarded before any y/N approval prompt, so they can't answer it by accident.
Ctrl+C stops the current run; Ctrl+C or Ctrl+D at the prompt quits.

## Workspace tools

Agents work on `workspace/` through `list_files`, `search_files` (regex search returning `path:line: text`),
`read_file`, `write_file` and `run_in_podman`. Everything an agent reads is sent to the LLM provider, so
`read_file`, `search_files` and `view_image` refuse `.env*` (except `.env.example`), `*.pem` and `*.key`
files. `read_file` also refuses images and other binary files.

## Images

- `view_image(paths)` shows workspace images (PNG, JPEG, WebP, GIF) to the role's model: one image, or up
  to 8 side by side on a labeled sheet. Transparency shows as a checkerboard and small sprites are enlarged
  with crisp pixels. It also returns exact facts the model can't judge by eye: size, transparency, color
  count, content box and frames. The picture is sent as a user message after the tool result. Only the
  role's latest 3 views keep their picture, to limit cost. Pictures are never stored in the chat history or
  checkpoints. The role's model must accept image input (the Mistral 5 models do). SVGs must be rendered
  to PNG first.
- `generate_image(prompt, path, references=[...])` creates an image with `IMAGE_MODEL` through
  OpenRouter's Images API and saves it as PNG/WebP. With references it edits the first image (e.g. "same
  knight, blue armor") or matches the style of the others. It adapts to the model's supported settings
  (transparent background, aspect ratio, reference count); small reference sprites are enlarged so the
  model can see them. Results are about 1K pixels; the artist normalizes them to exact sizes with Pillow
  in the sandbox.
- `IMAGE_GEN=ask` (default) asks before each generation (it costs money; the prompt shows the path,
  references and prompt); answer `a` to allow all for the CLI session. `on` allows, `off` removes the
  tool. At most `IMAGE_GEN_MAX_PER_TURN` generations and `VIEW_IMAGE_MAX_PER_TURN` views per agent turn.

## Web search

Roles with `web_search` in their `tools` (in the `app` team: `designer`, `system_architect` and
`cybersec`) can search for facts that may be newer than the model's training (current versions, CVEs, API
deprecations). Results are marked as untrusted content and say which engine answered.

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

## External consultant

Roles with `consult_external` in their `tools` can ask a stronger external coding agent CLI for advice
when they are stuck. In the presets these are the architects (`system_architect`, `game_architect`,
`engine_architect`, `devops_architect`), `coder`, `code_reviewer`, the security roles (`cybersec`,
`game_security`), `k8s_engineer`, `devops` and `playtester`; each prompt says when to use it. Creative,
art and docs roles don't have it. The tool runs `EXTERNAL_AGENT_CMD` on the host with the role's prompt,
in the `workspace/` directory, and returns its answer as an untrusted tool result. The default is
[Antigravity CLI](https://antigravity.google/docs/cli/headless) in headless mode:

```bash
agy --mode plan --output-format json --print-timeout 5m -p "<prompt>"
```

- Log in once with an interactive `agy` session; headless runs reuse the cached credentials.
- The external agent runs **outside the Podman sandbox** and can read the whole workspace, including
  files `read_file` refuses (`.env`, keys). The default command pins Antigravity's read-only `plan` mode:
  in headless mode, anything that needs approval (writes, risky commands) is denied. Never add
  `--dangerously-skip-permissions`; add `permissions.deny` rules in `~/.gemini/antigravity-cli/settings.json`
  for extra safety.
- It gives advice only. The calling role applies changes itself with `write_file`, so routing, the tool
  log and reviews keep working.
- It cannot see the chat; the tool tells the role to write a self-contained prompt (goal, file paths,
  what it tried, the question).
- Other CLIs work too: the prompt is appended as the last argument, or put where `{prompt}` appears.
  JSON answers with `response` (Antigravity) or `result` (Claude Code `--output-format json`) are
  unwrapped; anything else is used as plain text. See the setup example below for Claude Code and
  Codex.
- `EXTERNAL_AGENT=ask` (default) asks before each call and shows the full prompt; answer `a` to allow
  all for the CLI session. At most `EXTERNAL_AGENT_MAX_PER_TURN` calls per agent turn; each is stopped
  (with everything it started) after `EXTERNAL_AGENT_TIMEOUT_SEC` or on Ctrl+C.

### Setup example

1. Install the [Antigravity CLI](https://antigravity.google/docs/cli/headless) and log in once
   interactively, then check that headless mode works from the workspace:

   ```bash
   agy                      # interactive: sign in, then quit
   cd workspace
   agy --mode plan --output-format json -p "List the top-level files." | jq -r .response
   ```

2. Optional: configure it in `.env`. Without these lines the defaults below apply; quote values that
   contain spaces.

   ```dotenv
   EXTERNAL_AGENT=ask                  # ask (default) | on | off
   # Default command; e.g. add --model to pin a model (list them with `agy models`).
   EXTERNAL_AGENT_CMD="agy --mode plan --model gemini-4-hydrogen-medium --output-format json --print-timeout 5m -p"
   EXTERNAL_AGENT_TIMEOUT_SEC=360      # keep it above --print-timeout
   EXTERNAL_AGENT_MAX_PER_TURN=2
   ```

   Other agent CLIs, each limited to reading (the prompt is appended as the last argument, or goes
   where `{prompt}` is):

   ```dotenv
   # Claude Code: only read tools are pre-approved; in -p mode everything else is denied.
   EXTERNAL_AGENT_CMD="claude -p {prompt} --output-format json --allowedTools Read,Grep,Glob"
   # Codex CLI in its read-only sandbox.
   EXTERNAL_AGENT_CMD="codex exec --sandbox read-only"
   ```

3. Optional, for extra safety: deny risky actions in `~/.gemini/antigravity-cli/settings.json`
   ([rule syntax](https://antigravity.google/docs/permissions?tab=cli)):

   ```json
   {
     "permissions": {
       "deny": ["command(sudo)", "command(rm -rf)", "command(git push)"]
     }
   }
   ```

4. Use it. Roles call it on their own when stuck; you can also ask for it:

   ```text
   you: @arch we need lag compensation for hitscan weapons; consult the external agent on the options
     ⚠ game_architect wants to consult the external agent (it can read the workspace):
         agy: Goal: lag compensation for hitscan weapons in server/sim.py ...
     Allow? [y/N/a=allow all for this session]: y
   ```

   To switch it off, set `EXTERNAL_AGENT=off` (or `EXTERNAL_AGENT_CMD=` to empty).

## Remote deploy

The `deployer` role (optional in `app`, `game` and `devops`, with no flow entry: `/hire deployer`, then
`@ship ...` or `@deployer ...`) deploys the finished app to a server over SSH with two tools. Only this
role gets them, so no pipeline can reach a server on its own:

- `remote_upload(target, delete=False)` rsyncs `workspace/` to the target's directory (created if needed).
  It never uploads `.env*` (except `.env.example`/`.sample`/`.template`), `*.pem`, `*.key`, `.git`,
  virtualenvs, `node_modules` or caches, and skips symlinks that point outside the workspace. With
  `delete=True` remote files missing locally are removed, but excluded files such as the server's own
  `.env` are kept.
- `remote_exec(target, command)` runs one command in the target's directory, wrapped in the remote
  `timeout` (coreutils) so it stops after `REMOTE_TIMEOUT_SEC` even if the connection drops.

Set up:

1. Define targets: `REMOTE_TARGETS="staging=deploy@10.0.0.5:/srv/app,prod=prod-box:/srv/app"` (host is
   `user@host` or a `~/.ssh/config` alias, e.g. for a custom port; the path is absolute). The model only
   picks a target name; it never chooses hosts, paths or SSH options. Without targets the tools are not
   given to any role.
2. Use key auth through your ssh-agent or `~/.ssh/config`, and add the host key to `known_hosts` first
   (`ssh deploy@10.0.0.5 true`). SSH runs with `BatchMode=yes`, `StrictHostKeyChecking=yes`, no agent or
   port forwarding and no TTY, so it never prompts.
3. On the server, create a dedicated deploy user that can only do what deployment needs (e.g. run
   Podman/Docker or `sudo -n systemctl restart app` via a NOPASSWD rule) and keep secrets in a server-side
   `.env`. This is the real limit on what an agent can do.

Safety:

- `REMOTE_EXEC=ask` (default) asks before **every** remote call and shows the resolved host and path;
  `a` (allow all) never applies to remote calls. `off` removes the tools. There is no `on`.
- Remote output goes to the LLM provider, so commands that would print secrets are refused (`env`,
  `printenv`, reading `.env`/key files, `docker inspect` without `--format`, `compose config`,
  `kubectl get secret`), and `KEY=value` pairs whose name looks secret (`*PASSWORD*`, `*TOKEN*`,
  `*SECRET*`, `*API_KEY*`, ...) and private key blocks are redacted from the output. These guards are
  best effort; rely on the server's permissions.
- At most `REMOTE_EXEC_MAX_PER_TURN` commands per agent turn. Every call (target, command, exit code,
  duration) is appended to `REMOTE_AUDIT_LOG` as one JSON line.

### Setup example

A staging server at `10.0.0.5` running the app with rootless Podman compose, deployed to `/srv/app` by a
`deploy` user. The server needs `rsync` and `timeout` (coreutils).

1. On the server (once, as an admin):

   ```bash
   sudo apt install rsync podman podman-compose      # or your distro's equivalents
   sudo useradd --create-home --shell /bin/bash deploy
   sudo mkdir -p /srv/app && sudo chown deploy:deploy /srv/app
   sudo loginctl enable-linger deploy                 # rootless containers keep running after logout
   # Secrets live only on the server; uploads never overwrite this file.
   sudo -u deploy sh -c 'umask 077; cat > /srv/app/.env'   # paste the values, then Ctrl+D
   ```

   Only if the deploy needs root for one command (e.g. a systemd service), allow exactly that command
   with `sudo visudo -f /etc/sudoers.d/deploy`:

   ```text
   deploy ALL=(root) NOPASSWD: /usr/bin/systemctl restart app
   ```

   Avoid adding `deploy` to the `docker` group: that is equivalent to root on the server.

2. On your machine: a key for the deploy user. SSH runs in batch mode, so a key with a passphrase must be
   loaded in your ssh-agent (`ssh-add`). The first connection stores the host key in `known_hosts`;
   the last command must work without any prompt.

   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519_deploy
   ssh-copy-id -i ~/.ssh/id_ed25519_deploy.pub deploy@10.0.0.5
   ssh -o BatchMode=yes -i ~/.ssh/id_ed25519_deploy deploy@10.0.0.5 true && echo OK
   ```

   For a custom port, user or key, use an alias in `~/.ssh/config` and name it in the target:

   ```text
   Host staging-box
       HostName 10.0.0.5
       Port 2222
       User deploy
       IdentityFile ~/.ssh/id_ed25519_deploy
       IdentitiesOnly yes
   ```

3. In `.env`:

   ```dotenv
   # name=host:/absolute/path, separated by commas; host is user@host or a ~/.ssh/config alias.
   REMOTE_TARGETS="staging=staging-box:/srv/app,prod=deploy@prod.example.com:/srv/app"
   REMOTE_EXEC=ask                 # ask (default) | off
   REMOTE_TIMEOUT_SEC=900          # per command or upload; image builds can be slow
   REMOTE_EXEC_MAX_PER_TURN=15
   REMOTE_AUDIT_LOG=remote_audit.log
   ```

4. Deploy from the chat. You approve each upload and command, and see the resolved host and path:

   ```text
   you: /hire deployer
   you: @ship deploy to staging
     · deployer → read_file(compose.yaml)
     ⚠ deployer wants to run on a REMOTE server:
         staging (staging-box:/srv/app): upload workspace/ (secrets and caches excluded)
     Allow? [y/N]: y
     ⚠ deployer wants to run on a REMOTE server:
         staging (staging-box:/srv/app): podman-compose up -d --build
     Allow? [y/N]: y
     ...
   ```

   Review what ran afterwards with `jq . remote_audit.log`.

## Sandbox

`run_in_podman` runs commands in a Podman container with the workspace mounted at `/workspace`. The
container:

- runs as your user (`--userns=keep-id`), with all capabilities dropped and a read-only root filesystem;
- has no network unless allowed (see `SANDBOX_NETWORK`);
- uses the image, memory, CPU, process and time limits of the chosen sandbox profile;
- in Python profiles, activates a persistent virtualenv at `workspace/.sandbox-venv`, so dependencies
  installed once (with network) stay available for later offline test runs;
- is killed when it exceeds the profile's timeout.

### Sandbox profiles

Profiles in [`sandbox/profiles.yaml`](sandbox/profiles.yaml) (`SANDBOX_PROFILES`) define what a sandbox
run uses. The model only picks a profile name through `run_in_podman(command, network, profile)`; images
and limits are yours to set. The shipped profiles:

| Profile | Image | Limits | For |
| --- | --- | --- | --- |
| `python` | `PODMAN_IMAGE` (`python:3.12-slim`) | 512m, 1 CPU, 128 pids, `PODMAN_TIMEOUT_SEC` | Python, with the persistent venv |
| `node` | `node:22-slim` | 2g, 2 CPUs, 512 pids | npm/TypeScript; npm cache in `.cache/npm` |
| `android` | `localhost/crewforge-android` (built locally) | 6g, 4 CPUs, 4096 pids, 1g `/tmp`, 900s | Kotlin/Java Android apps with Gradle; SDK and Gradle caches in `.cache/` |

A role lists the profiles it may use in its front matter; the first is its default. `coder`,
`code_reviewer` and `playtester` have `[python, node, android]`; roles without the list get the first
profile in the file (`python`). Each role's `run_in_podman` description lists its profiles with their
descriptions, which tell the model how to build and test there.

```yaml
sandbox_profiles: [python, node, android]   # in roles/<role>.md
```

A profile can set `description`, `image`, `memory`, `cpus`, `pids`, `tmpfs` (size of `/tmp`), `timeout`,
`venv` (`""` for images without Python), `setup` (a shell snippet run before every command; exit 98 if
it fails) and `env`. Unknown keys, bad sizes and unknown profile names in roles are reported at startup
and on `/team reload`. Without the file there is one `default` profile built from the `PODMAN_*` and
`SANDBOX_*` settings.

Caches belong under `workspace/.cache`: it survives between runs, so a dependency download with network
is needed only once, and it is never listed, searched or uploaded (neither are `.gradle` and `.kotlin`).

Android:

```bash
scripts/sandbox-images.sh build android        # JDK 17, Android SDK platform 36, build-tools 36.0.0
scripts/sandbox-images.sh build android --build-arg ANDROID_PLATFORM=35 --build-arg BUILD_TOOLS=35.0.0
scripts/sandbox-images.sh list                 # which local images are built
```

- The image's SDK is read-only, so the profile's `setup` copies it once to `workspace/.cache/android-sdk`
  (writable, about 600 MB). On a build with network, Gradle installs the platform and build-tools the
  project needs there; `--build-arg`s only change what is preinstalled. Use `--build-arg JDK=21` for
  projects that need a newer JDK.
- The first build needs network (`network=True`) to download Gradle, the dependencies and missing SDK
  packages; later builds run offline with `--offline`. Expect about 1.5 GB of caches per workspace.
- Unit tests, lint and `assembleDebug` work. Instrumented tests (`connectedAndroidTest`) and emulators
  need KVM and do not run in the sandbox.
- Images named `localhost/...` are never pulled; when one is missing, the agent is told to ask you to
  build it.

To add a stack (e.g. Go, Rust, .NET), add a profile with a registry image, or put
`sandbox/<name>.Containerfile` next to the others, build it with `scripts/sandbox-images.sh build <name>`
and use `image: localhost/crewforge-<name>:latest`. Then add the profile to the roles that need it.

## Configuration

All settings can be put in `.env` or exported.

| Variable | Default | Meaning |
| --- | --- | --- |
| `OPENROUTER_API_KEY` | (required) | OpenRouter API key. |
| `SUPERVISOR_MODEL` | `mistralai/mistral-5-nano` | Router model. |
| `TEAM` | `app` | Team preset for new sessions (`teams/<TEAM>.yaml`). |
| `<ROLE>_MODEL` | `model` in `roles/<role>.md` | Per-role model, e.g. `DESIGNER_MODEL`, `CODER_MODEL`, `GAME_ARTIST_MODEL`. |
| `LLM_TIMEOUT_SEC` / `LLM_MAX_RETRIES` | `45` / `2` | Per LLM call. |
| `SANDBOX_NETWORK` | `ask` | `off`: never; `ask`: prompt you per command; `on`: allow when requested. |
| `WEB_SEARCH` | `ask` | `off`: no web search tool; `ask`: prompt you per search; `on`: allow. |
| `WEB_SEARCH_MAX_PER_TURN` / `WEB_SEARCH_MAX_RESULTS` | `3` / `3` | Search caps. |
| `WEB_SEARCH_ENGINE` | `searxng` | Primary engine: `searxng` or `openrouter`. |
| `WEB_SEARCH_FALLBACK` | `openrouter` | Engine used when the primary fails; `none` disables failover. |
| `SEARXNG_URL` / `SEARXNG_TIMEOUT_SEC` | `http://127.0.0.1:8888` / `10` | Local SearXNG instance. |
| `SEARXNG_MANAGE` | `1` | Start SearXNG with the app and stop it on exit (only for a local `SEARXNG_URL`). |
| `WEB_SEARCH_MODEL` | `mistralai/mistral-5-nano` | Model that runs the OpenRouter search and summarizes the results. |
| `IMAGE_GEN` | `ask` | `off`: no `generate_image` tool; `ask`: prompt you per image; `on`: allow. |
| `IMAGE_MODEL` | `bytedance-seed/seedream-5-0-flash` | OpenRouter image model ([list](https://openrouter.ai/models?output_modalities=image)); about $0.02 per image. |
| `IMAGE_GEN_MAX_PER_TURN` / `VIEW_IMAGE_MAX_PER_TURN` | `4` / `8` | Image caps per agent turn. |
| `IMAGE_TIMEOUT_SEC` | `180` | Per image generation request. |
| `MCP_WRITES` | `ask` | MCP tools that may change something (commit, push, create PR): `off` removes them, `ask` prompts you per call, `on` allows. |
| `EXTERNAL_AGENT` | `ask` | `off`: no `consult_external` tool; `ask`: prompt you per call; `on`: allow. |
| `EXTERNAL_AGENT_CMD` | `agy --mode plan --output-format json --print-timeout 5m -p` | External agent command; the prompt is appended or replaces `{prompt}`. Empty disables the tool. |
| `EXTERNAL_AGENT_TIMEOUT_SEC` / `EXTERNAL_AGENT_MAX_PER_TURN` | `360` / `2` | Per consultation / per agent turn. |
| `REMOTE_TARGETS` | (none) | Deploy targets, `name=host:/abs/path` separated by commas; none disables the remote tools. |
| `REMOTE_EXEC` | `ask` | `off`: no remote tools; `ask`: prompt you for every remote call (no allow-all). |
| `REMOTE_TIMEOUT_SEC` / `REMOTE_EXEC_MAX_PER_TURN` | `600` / `15` | Per remote command or upload / remote commands per agent turn. |
| `REMOTE_AUDIT_LOG` | `remote_audit.log` | JSON-lines log of every remote call. |
| `PODMAN_IMAGE` | `python:3.12-slim` | Sandbox image of profiles without `image` (the `python` profile). |
| `PODMAN_TIMEOUT_SEC` | `60` | Sandbox command timeout of profiles without `timeout`. |
| `SANDBOX_USERNS` | `keep-id` | Podman user namespace; set empty for rootful Podman. |
| `SANDBOX_VENV` | `/workspace/.sandbox-venv` | Persistent venv path of profiles without `venv`; empty disables it. |
| `SANDBOX_PROFILES` | `sandbox/profiles.yaml` | Sandbox profiles file (see [Sandbox profiles](#sandbox-profiles)). |
| `MAX_TURNS_PER_USER_MESSAGE` | `12` | Agent turns per user message, for teams without `max_turns`. |
| `MAX_<LOOP>_ROUNDS` | `loops` in the team file | Per-message cap of a flow loop, e.g. `MAX_REVISION_ROUNDS=5` (fix cycles), `MAX_DESIGN_ROUNDS=1`. |
| `MAX_TOOL_STEPS` | `15` | Tool rounds per agent turn; the agent is warned 2 rounds before the end, then must summarize. |
| `<ROLE>_MAX_TOOL_STEPS` | `max_tool_steps` in the role file, else `MAX_TOOL_STEPS` | Per-role tool rounds, e.g. `CODER_MAX_TOOL_STEPS=25`. |
| `MAX_CONTEXT_TOKENS` | `24000` | Approximate history budget sent to each agent. |
| `WORKSPACE_DIR`, `ROLES_DIR`, `TEAMS_DIR`, `CHAT_DB_PATH` | project folders | Paths. |
| `VERBOSE` | `0` | `1` shows routing reasons and tool results. |

MCP servers are configured in `MCP_SERVERS` in `crewforge/config.py` and assigned to roles via `mcp_servers`
in their front matter. The presets use two keys: `domain_knowledge` (`system_architect`, `devops_architect`)
and `git` (`release_manager`). A role whose server is not configured works without those tools and says
so. MCP tools that may change something need approval (`MCP_WRITES`): a tool counts as read-only when the
server marks it `readOnlyHint`, or, without annotations, when its name has a read word (`get`, `list`,
`status`, `log`, `diff`, ...) and no write word (`commit`, `push`, `create`, ...); everything else is a
write.

## Development

```bash
uv run pytest
uv run ruff check .
```

Code layout in `crewforge/`: `config.py` (settings), `team.py` (role/team loading, validation, flow
helpers), `tools.py` (workspace tools, sandbox, web search), `images.py` (`view_image`, `generate_image`),
`external.py` (`consult_external`), `remote.py` (`remote_upload`, `remote_exec`), `subproc.py` (host
commands with timeout and cleanup), `sandbox.py` (sandbox profiles), `workspace.py` (path and
secret-file checks, output truncation),
`approvals.py` (approval policy and per-turn limits), `context.py` (per-agent history), `agents.py`,
`supervisor.py` (flow routing), `graph.py`, `cli.py`. Roles are in `roles/`, team presets in `teams/`,
sandbox profiles and Containerfiles in `sandbox/`.
