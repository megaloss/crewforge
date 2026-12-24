"""Remote deploy tools: upload the workspace to a configured target and run commands there over SSH.

The model only names a target from REMOTE_TARGETS; hosts, paths and SSH options are fixed here. Every
call needs the user's approval (REMOTE_EXEC=ask) and is appended to REMOTE_AUDIT_LOG. The secret guards
below are best effort: the real limit is what the target's SSH user is allowed to do on the server.
"""

import json
import logging
import re
import shlex
import time
from datetime import UTC, datetime

from langchain_core.tools import BaseTool, tool

from .config import RemoteTarget, settings
from .subproc import run_command
from .workspace import (
    CONTROL_CHARS_RE,
    IGNORED_DIRS,
    SECRET_ALLOWED,
    SECRET_PATTERNS,
    truncate_middle,
    workspace_root,
)

log = logging.getLogger(__name__)

REMOTE_TOOLS = {"remote_exec", "remote_upload"}
SSH_OPTIONS = [
    "-o", "BatchMode=yes",  # never prompt for passwords or passphrases
    "-o", "StrictHostKeyChecking=yes",  # only hosts already in known_hosts
    "-o", "ConnectTimeout=15",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=3",
    "-o", "ForwardAgent=no",
    "-o", "ForwardX11=no",
    "-o", "ClearAllForwardings=yes",
    "-o", "RequestTTY=no",
]
# The local ssh/rsync gets this much longer than the remote `timeout`, so the remote side stops first.
LOCAL_GRACE_SEC = 30

_READERS = (
    r"\b(?:cat|less|more|head|tail|grep|egrep|fgrep|rg|awk|sed|strings|xxd|od|hexdump|base64|nl|tac|diff)\b"
)
_SECRET_FILES = (
    r"(?:\.env(?![\w.-]*(?:example|sample|template))|\.pem\b|\.key\b|id_rsa|id_ed25519|id_ecdsa"
    r"|\.ssh/|/etc/shadow)"
)
SECRET_COMMANDS = [
    (re.compile(_READERS + r"[^;&|\n]*" + _SECRET_FILES), "reads a secret file"),
    (re.compile(r"\bprintenv\b|/proc/[^\s;&|]*/environ"), "prints environment variables"),
    (re.compile(r"(?:^|[;&|(]\s*)(?:env|set|export\s+-p|declare\s+-[px])\s*(?:$|[;&|)])"),
     "prints environment variables"),
    (re.compile(r"\b(?:docker|podman)\s+(?:container\s+)?inspect\b(?![^;&|\n]*(?:--format|\s-f)\b)"),
     "inspect without --format prints the container environment"),
    (re.compile(r"\bcompose\b[^;&|\n]*\bconfig\b"), "compose config prints resolved secrets"),
    (re.compile(r"\bkubectl\s+(?:get|describe)\s+secrets?\b"), "prints Kubernetes secrets"),
]
_SECRET_NAME = (
    r"[\w.-]*(?:secret|password|passwd|token|api[_-]?key|private[_-]?key|access[_-]?key|credential)[\w.-]*"
)
SECRET_VALUE_RE = re.compile(rf"(?i)({_SECRET_NAME}\"?\s*[=:]\s*)(\"[^\"\n]*\"|'[^'\n]*'|[^\s\"',;]+)")
PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)


def find_target(name: str) -> RemoteTarget | None:
    return settings.remote_targets.get(name)


def _target_names() -> str:
    return ", ".join(settings.remote_targets) or "(none configured)"


def secret_risk(command: str) -> str | None:
    for pattern, reason in SECRET_COMMANDS:
        if pattern.search(command):
            return reason
    return None


def precheck(call: dict) -> str | None:
    """Error text if a remote call would be rejected without running; such calls need no approval."""
    args = call.get("args") or {}
    if find_target(str(args.get("target", ""))) is None:
        return f"Error: unknown target {args.get('target')!r}. Configured targets: {_target_names()}."
    if call["name"] == "remote_exec":
        command = str(args.get("command", "")).strip()
        if not command:
            return "Error: empty command."
        if CONTROL_CHARS_RE.search(command):
            return "Error: the command contains control characters (e.g. \\r or escape codes); remove them."
        reason = secret_risk(command)
        if reason:
            return (
                f"Error: blocked because this command {reason}; its output would go to the LLM provider. "
                "Check secrets without printing them, e.g. `test -s .env && echo present`."
            )
    return None


def describe_call(call: dict) -> str:
    """Approval text: the resolved host and path, so the user sees exactly where it runs."""
    args = call.get("args") or {}
    target = find_target(str(args.get("target", "")))
    where = f"{args.get('target')} ({target})" if target else repr(args.get("target"))
    if call["name"] == "remote_upload":
        extra = "; DELETES remote files missing locally" if args.get("delete") else ""
        return f"{where}: upload workspace/ (secrets and caches excluded){extra}"
    return f"{where}: {args.get('command')}"


def redact(text: str) -> str:
    text = PRIVATE_KEY_RE.sub("[REDACTED PRIVATE KEY]", text)
    return SECRET_VALUE_RE.sub(r"\1[REDACTED]", text)


def build_ssh_cmd(target: RemoteTarget, command: str) -> list[str]:
    remote = (
        f"cd {shlex.quote(target.path)} && "
        f"timeout -k 10 {settings.remote_timeout_sec} sh -c {shlex.quote(command)}"
    )
    return ["ssh", *SSH_OPTIONS, "--", target.host, remote]


def _any_case(pattern: str) -> str:
    """rsync filters are case-sensitive, unlike is_secret: `*.key` -> `*.[kK][eE][yY]`."""
    return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in pattern)


def build_rsync_cmd(target: RemoteTarget, delete: bool = False) -> list[str]:
    filters = [f"--include={_any_case(name)}" for name in sorted(SECRET_ALLOWED)]
    filters += [f"--exclude={_any_case(pattern)}" for pattern in SECRET_PATTERNS]
    filters += [f"--exclude={d}/" for d in sorted(IGNORED_DIRS)]
    return [
        "rsync", "-rlptz", "--safe-links", "--stats",
        "-e", shlex.join(["ssh", *SSH_OPTIONS]),
        f"--rsync-path=mkdir -p {shlex.quote(target.path)} && rsync",
        f"--timeout={settings.remote_timeout_sec}",
        *filters,
        # Excluded files (e.g. the server's own .env) are never deleted, even with --delete.
        *(["--delete"] if delete else []),
        f"{workspace_root()}/",
        f"{target.host}:{target.path}/",
    ]


def _audit(tool_name: str, target: str, detail: str, code: int | str, seconds: float) -> None:
    entry = {
        "time": datetime.now(UTC).isoformat(timespec="seconds"),
        "tool": tool_name,
        "target": target,
        "detail": detail,
        "exit": code,
        "seconds": round(seconds, 1),
    }
    try:
        settings.remote_audit_log.parent.mkdir(parents=True, exist_ok=True)
        with settings.remote_audit_log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError as exc:
        log.warning("Could not write the remote audit log %s: %s", settings.remote_audit_log, exc)


async def _run(tool_name: str, target: RemoteTarget, cmd: list[str], detail: str) -> str:
    started = time.monotonic()
    try:
        code, stdout, stderr = await run_command(cmd, settings.remote_timeout_sec + LOCAL_GRACE_SEC)
    except FileNotFoundError:
        _audit(tool_name, target.name, detail, "missing binary", 0)
        return f"Error: {cmd[0]!r} binary not found on the host."
    except TimeoutError:
        _audit(tool_name, target.name, detail, "timeout", time.monotonic() - started)
        return f"Error: timed out after {settings.remote_timeout_sec}s."
    _audit(tool_name, target.name, detail, code, time.monotonic() - started)
    notes = {
        124: "\nNOTE: the command hit the remote timeout and was stopped.",
        255: "\nNOTE: exit 255 usually means SSH failed (host key, auth or network); tell the user.",
    }
    output = (
        f"EXIT CODE: {code}{notes.get(code, '') if tool_name == 'remote_exec' else ''}\n"
        f"STDOUT:\n{stdout.strip() or '(empty)'}\n"
        f"STDERR:\n{stderr.strip() or '(empty)'}"
    )
    return truncate_middle(redact(output), settings.max_tool_output_chars)


@tool
async def remote_exec(target: str, command: str) -> str:
    """Run one shell command on a configured remote deploy target over SSH, in the target's app
    directory (where remote_upload puts the workspace). The user approves every call.

    Run one step per call and check the exit code before the next step. Commands cannot prompt (no
    password sudo, no interactive tools) and are stopped at the remote timeout. Never print secrets:
    no env/printenv, no reading .env or key files, no `docker inspect` without --format.
    """
    error = precheck({"name": "remote_exec", "args": {"target": target, "command": command}})
    if error:
        return error
    resolved = find_target(target)
    return await _run("remote_exec", resolved, build_ssh_cmd(resolved, command), command)


@tool
async def remote_upload(target: str, delete: bool = False) -> str:
    """Upload the workspace to a configured remote deploy target's app directory with rsync, creating
    it if needed. Secret files (.env*, *.pem, *.key; .env.example is kept), .git, virtualenvs and caches
    are never uploaded. Set delete=True only to remove remote files that no longer exist locally
    (excluded files such as the server's own .env are kept). The user approves every call.
    """
    error = precheck({"name": "remote_upload", "args": {"target": target}})
    if error:
        return error
    resolved = find_target(target)
    return await _run("remote_upload", resolved, build_rsync_cmd(resolved, delete), f"upload delete={delete}")


def with_targets(t: BaseTool) -> BaseTool:
    """A copy of a remote tool whose description lists the configured target names."""
    return t.model_copy(update={"description": f"{t.description}\nConfigured targets: {_target_names()}."})
