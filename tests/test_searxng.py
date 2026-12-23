import os
import subprocess

import pytest

from crewforge import searxng
from crewforge.searxng import SearxngService

REAL_POPEN = subprocess.Popen


@pytest.fixture
def service(isolated_settings, monkeypatch, tmp_path):
    monkeypatch.setattr(isolated_settings, "searxng_manage", True)
    monkeypatch.setattr(isolated_settings, "web_search", "ask")
    monkeypatch.setattr(searxng.tempfile, "gettempdir", lambda: str(tmp_path))
    calls: list[list[str]] = []

    class Proc:
        returncode = 0

        def poll(self):
            return 0

    def fake_popen(cmd, **kwargs):
        calls.append(cmd)
        return Proc()

    monkeypatch.setattr(searxng.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(searxng.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    svc = SearxngService()
    return svc, calls, monkeypatch


def _actions(calls):
    return [cmd[1] for cmd in calls]


def test_starts_when_down_and_stops_on_exit(service):
    svc, calls, monkeypatch = service
    monkeypatch.setattr(svc, "is_up", lambda: False)

    svc.start_in_background()
    svc.stop()

    assert _actions(calls) == ["start", "stop"]


def test_already_running_is_not_restarted_but_still_stopped_on_exit(service):
    svc, calls, monkeypatch = service
    monkeypatch.setattr(svc, "is_up", lambda: True)

    svc.start_in_background()
    svc.stop()

    assert _actions(calls) == ["stop"]


def test_not_stopped_while_another_app_uses_it(service):
    svc, calls, monkeypatch = service
    monkeypatch.setattr(svc, "is_up", lambda: True)
    other = REAL_POPEN(["sleep", "30"])
    try:
        svc.start_in_background()
        (svc._users_dir / str(other.pid)).touch()  # a second app window
        (svc._users_dir / "999999999").touch()  # stale entry from a crashed app
        svc.stop()
        assert _actions(calls) == []
        assert not (svc._users_dir / "999999999").exists()
    finally:
        other.kill()
        other.wait()


@pytest.mark.parametrize(
    ("attr", "value"),
    [
        ("searxng_manage", False),
        ("web_search", "off"),
        ("searxng_url", "http://search.example.com:8888"),
        ("web_search_engine", "openrouter"),
    ],
)
def test_not_managed_when_not_needed(service, attr, value, isolated_settings):
    svc, calls, monkeypatch = service
    monkeypatch.setattr(isolated_settings, attr, value)
    if attr == "web_search_engine":
        monkeypatch.setattr(isolated_settings, "web_search_fallback", "none")

    svc.start_in_background()
    svc.stop()

    assert calls == [] and not svc._users_dir.joinpath(str(os.getpid())).exists()
