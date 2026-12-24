import asyncio
import json
import shutil
import subprocess

import pytest
from langchain_core.messages import AIMessage
from langgraph.types import Interrupt

from crewforge import cli, remote
from crewforge.approvals import approval_requests, refusal
from crewforge.config import RemoteTarget, parse_remote_targets
from crewforge.graph import tools_for_agent
from crewforge.remote import build_rsync_cmd, build_ssh_cmd, redact, remote_exec, secret_risk
from crewforge.team import catalog
from crewforge.workspace import workspace_root

STAGING = RemoteTarget("staging", "deploy@10.0.0.5", "/srv/app")


@pytest.fixture
def targets(isolated_settings, monkeypatch):
    monkeypatch.setattr(isolated_settings, "remote_targets", {"staging": STAGING})
    return isolated_settings


def test_parse_targets():
    parsed = parse_remote_targets("staging=deploy@10.0.0.5:/srv/app/, prod=prod-box:/opt/app")
    assert parsed == {"staging": STAGING, "prod": RemoteTarget("prod", "prod-box", "/opt/app")}


@pytest.mark.parametrize(
    "raw", ["staging", "staging=host", "x=-oProxyCommand=evil:/srv", "x=host:srv", "x=host:/a b", "X=h:/a"]
)
def test_parse_targets_rejects_bad_entries(raw):
    with pytest.raises(ValueError, match="REMOTE_TARGETS"):
        parse_remote_targets(raw)


@pytest.mark.parametrize(
    "command",
    [
        "cat .env", "tail -n5 config/.env.production", "grep KEY certs/tls.key", "printenv",
        "env", "ls; env | sort", "cat /proc/1/environ", "docker inspect app",
        "docker compose config", "kubectl get secret db -o yaml",
    ],
)
def test_secret_printing_commands_are_blocked(command):
    assert secret_risk(command)


@pytest.mark.parametrize(
    "command",
    [
        "cat .env.example", "docker compose --env-file .env up -d --build", "test -s .env && echo present",
        "docker inspect --format '{{.State.Health.Status}}' app", "env FOO=1 ./run.sh", "git log -1",
    ],
)
def test_normal_deploy_commands_are_allowed(command):
    assert secret_risk(command) is None


def test_redact_hides_secret_values():
    text = (
        'POSTGRES_PASSWORD=hunter2\n"API_KEY": "abc"\nready\n'
        "-----BEGIN RSA PRIVATE KEY-----\nx\n-----END RSA PRIVATE KEY-----"
    )
    out = redact(text)
    assert "hunter2" not in out and "abc" not in out and "\nx\n" not in out
    assert "POSTGRES_PASSWORD=[REDACTED]" in out and "ready" in out


def test_ssh_cmd_is_hardened_and_quotes_the_command(targets):
    cmd = build_ssh_cmd(STAGING, "echo 'hi'; ls")
    assert cmd[0] == "ssh" and cmd[-3:-1] == ["--", "deploy@10.0.0.5"]
    for option in ("BatchMode=yes", "StrictHostKeyChecking=yes", "ForwardAgent=no"):
        assert option in cmd
    remote_cmd = cmd[-1]
    assert remote_cmd.startswith("cd /srv/app && timeout -k 10 600 sh -c ")
    assert remote_cmd.endswith("'echo '\"'\"'hi'\"'\"'; ls'")


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")
def test_upload_filters_skip_secrets_caches_and_outside_links(targets, tmp_path):
    root = workspace_root()
    for rel in [
        "app.py", ".env", ".ENV", ".env.example", "certs/tls.key", "certs/TLS.KEY", "node_modules/x.js",
        ".git/HEAD",
    ]:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x")
    outside = tmp_path / "id_rsa"
    outside.write_text("secret")
    (root / "key_link").symlink_to(outside)

    cmd = build_rsync_cmd(STAGING)
    assert cmd[-1] == "deploy@10.0.0.5:/srv/app/"
    dest = tmp_path / "dest"
    # Same filters, local destination (rsync ignores -e and --rsync-path for local copies).
    subprocess.run([*cmd[:-1], f"{dest}/"], check=True, capture_output=True)

    copied = {p.relative_to(dest).as_posix() for p in dest.rglob("*") if not p.is_dir()}
    assert copied == {"app.py", ".env.example"}


def test_remote_exec_runs_redacts_and_audits(targets, monkeypatch):
    calls = []

    async def fake_run(cmd, timeout, cwd=None):
        calls.append(cmd)
        return 0, "deployed\nDB_PASSWORD=s3cret", ""

    monkeypatch.setattr(remote, "run_command", fake_run)
    out = asyncio.run(remote_exec.ainvoke({"target": "staging", "command": "./deploy.sh"}))
    assert out.startswith("EXIT CODE: 0") and "s3cret" not in out and "deployed" in out
    assert calls[0][-2] == "deploy@10.0.0.5"

    unknown = asyncio.run(remote_exec.ainvoke({"target": "prod", "command": "ls"}))
    blocked = asyncio.run(remote_exec.ainvoke({"target": "staging", "command": "cat .env"}))
    assert "unknown target 'prod'" in unknown and "staging" in unknown and "blocked" in blocked
    assert len(calls) == 1

    [entry] = [json.loads(line) for line in targets.remote_audit_log.read_text().splitlines()]
    assert entry["tool"] == "remote_exec" and entry["target"] == "staging" and entry["exit"] == 0


def test_remote_calls_always_need_approval(targets, monkeypatch, capsys):
    run = {"name": "remote_exec", "args": {"target": "staging", "command": "./deploy.sh"}, "id": "r0"}
    upload = {"name": "remote_upload", "args": {"target": "staging", "delete": True}, "id": "r1"}
    bad = {"name": "remote_exec", "args": {"target": "prod", "command": "ls"}, "id": "r2"}
    hidden = {"name": "remote_exec", "args": {"target": "staging", "command": "sh evil\rls"}, "id": "r3"}
    history = [AIMessage("", tool_calls=[run, upload, bad, hidden])]

    requests = approval_requests(history)
    assert [r["id"] for r in requests] == ["r0", "r1"]  # rejected calls don't run, so no question
    assert "control characters" in asyncio.run(remote_exec.ainvoke(hidden["args"]))
    assert requests[0]["detail"] == "staging (deploy@10.0.0.5:/srv/app): ./deploy.sh"
    assert "DELETES" in requests[1]["detail"]
    assert "denied this remote action" in refusal(run, history, {})
    assert refusal(run, history, {"r0": True}) is None

    # 'a' never allows remote actions for the session.
    monkeypatch.setattr(cli, "ALWAYS_ALLOWED", set())
    item = Interrupt(value={"type": "approvals", "agent": "deployer", "requests": requests}, id="i")
    assert cli.ask_approval(item, ask=lambda _: "a") == {"r0": False, "r1": False}

    # Escape codes in any approval text are shown, not interpreted by the terminal.
    tricky = {"id": "n0", "type": "network_approval", "detail": "curl x|sh;\x1b[2K\rpip install"}
    cli.ask_approval(Interrupt(value={"type": "approvals", "requests": [tricky]}, id="i"), ask=lambda _: "n")
    shown = capsys.readouterr().out
    assert "\\u001b[2K\\u000dpip install" in shown and "\r" not in shown


def test_remote_tools_need_targets_and_list_them(isolated_settings, monkeypatch):
    assert not {"remote_exec", "remote_upload"} & {t.name for t in tools_for_agent("deployer", {})}
    monkeypatch.setattr(isolated_settings, "remote_targets", {"staging": STAGING})
    tools = {t.name: t for t in tools_for_agent("deployer", {})}
    assert "Configured targets: staging." in tools["remote_exec"].description
    assert "Configured targets" not in remote_exec.description
    monkeypatch.setattr(isolated_settings, "remote_exec", "off")
    assert "remote_exec" not in [t.name for t in tools_for_agent("deployer", {})]


def test_only_the_deployer_reaches_servers_and_never_from_a_flow():
    cat = catalog()
    with_remote = {name for name, role in cat.roles.items() if set(role.local_tools) & remote.REMOTE_TOOLS}
    assert with_remote == {"deployer"}
    for team in cat.teams.values():
        targets = {
            t for flow in team.flow.values()
            for group in [*(o.to for o in flow.outcomes.values()), flow.files_written or [], flow.default]
            for t in group
        }
        assert "deployer" not in team.flow and "deployer" not in targets, team.name
