import asyncio
import sys
import time
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from langgraph.types import Interrupt

from crewforge import cli
from crewforge.approvals import approval_requests, refusal
from crewforge.external import EXTERNAL_HEADER, build_external_cmd, consult_external
from crewforge.graph import tools_for_agent
from crewforge.subproc import run_command
from crewforge.workspace import workspace_root


def _agent(isolated_settings, monkeypatch, script: str, timeout: int = 10):
    cmd = f"{sys.executable} -c {script!r}"
    monkeypatch.setattr(isolated_settings, "external_agent_cmd", cmd)
    monkeypatch.setattr(isolated_settings, "external_agent_timeout_sec", timeout)


def _consult(prompt: str) -> str:
    return asyncio.run(consult_external.ainvoke({"prompt": prompt}))


def test_json_answer_runs_in_workspace(isolated_settings, monkeypatch):
    _agent(isolated_settings, monkeypatch, (
        "import json, os, sys; "
        "print(json.dumps({'status': 'SUCCESS', 'response': os.getcwd() + '|' + sys.argv[-1][-9:]}))"
    ))
    out = _consult("why fail?")
    assert out == f"{EXTERNAL_HEADER}{workspace_root()}|why fail?"


def test_error_status_and_plain_text(isolated_settings, monkeypatch):
    _agent(isolated_settings, monkeypatch, (
        "import json; print(json.dumps({'status': 'ERROR', 'response': '', 'error': 'quota exceeded'}))"
    ))
    assert "quota exceeded" in _consult("q")
    _agent(isolated_settings, monkeypatch, "print('use a lock')")
    assert _consult("q").endswith("use a lock")


def test_prompt_placeholder_and_missing_binary(isolated_settings, monkeypatch):
    monkeypatch.setattr(isolated_settings, "external_agent_cmd", "tool ask {prompt} --json")
    cmd = build_external_cmd("hi")
    assert cmd[:2] == ["tool", "ask"] and cmd[2].endswith("hi") and cmd[3] == "--json"
    monkeypatch.setattr(isolated_settings, "external_agent_cmd", "no-such-agent-binary -p")
    assert "not found" in _consult("q")


def test_timeout_kills_the_agent(isolated_settings, monkeypatch):
    _agent(isolated_settings, monkeypatch, "import time; time.sleep(30)", timeout=1)
    started = time.monotonic()
    assert "timed out after 1s" in _consult("q")
    assert time.monotonic() - started < 5


def test_background_children_neither_block_nor_survive():
    started = time.monotonic()
    code, out, _ = asyncio.run(run_command(["sh", "-c", "sleep 37 & echo $!"], timeout=20))
    assert code == 0 and time.monotonic() - started < 10
    stat = Path(f"/proc/{out.strip()}/stat")
    for _ in range(50):
        if not stat.exists() or stat.read_text().split()[2] == "Z":
            break
        time.sleep(0.05)
    else:
        pytest.fail("background child still running")


def test_approval_limit_and_allow_all(isolated_settings, monkeypatch):
    monkeypatch.setattr(isolated_settings, "external_agent_max_per_turn", 1)
    calls = [{"name": "consult_external", "args": {"prompt": f"q{i}"}, "id": f"x{i}"} for i in range(2)]
    history = [AIMessage("", tool_calls=calls)]
    [request] = approval_requests(history)
    assert request["type"] == "external_agent_approval" and request["detail"].endswith("q0")
    assert "denied" in refusal(calls[0], history, {})
    assert refusal(calls[0], history, {"x0": True}) is None
    assert "limit reached" in refusal(calls[1], history, {"x1": True})

    monkeypatch.setattr(cli, "ALWAYS_ALLOWED", set())
    item = Interrupt(value={"type": "approvals", "agent": "coder", "requests": [request]}, id="i")
    assert cli.ask_approval(item, ask=lambda _: "a") == {"x0": True}
    assert cli.ask_approval(item, ask=lambda _: pytest.fail("asked again")) == {"x0": True}


def test_off_or_no_command_removes_the_tool(isolated_settings, monkeypatch):
    assert "consult_external" in [t.name for t in tools_for_agent("coder", {})]
    monkeypatch.setattr(isolated_settings, "external_agent_cmd", "")
    assert "consult_external" not in [t.name for t in tools_for_agent("coder", {})]
    monkeypatch.setattr(isolated_settings, "external_agent_cmd", "agy -p")
    monkeypatch.setattr(isolated_settings, "external_agent", "off")
    assert "consult_external" not in [t.name for t in tools_for_agent("coder", {})]
