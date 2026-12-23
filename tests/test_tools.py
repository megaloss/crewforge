import asyncio

import pytest

from crewforge import tools
from crewforge.tools import (
    build_podman_cmd,
    list_files,
    read_file,
    run_in_podman,
    safe_path,
    search_files,
    truncate_middle,
)


@pytest.mark.parametrize("path", ["../secret", "/etc/passwd", "a/../../b"])
def test_safe_path_blocks_escapes(path):
    with pytest.raises(ValueError):
        safe_path(path)


def test_safe_path_blocks_symlink_escape(isolated_settings, tmp_path):
    root = tools.workspace_root()
    (root / "link").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        safe_path("link/chat.sqlite")


def test_truncate_middle_keeps_head_and_tail():
    text = "HEAD" + "x" * 10_000 + "1 failed, 2 passed"
    out = truncate_middle(text, 500)
    assert len(out) <= 500
    assert out.startswith("HEAD") and out.endswith("1 failed, 2 passed")
    assert "chars truncated" in out


def test_read_file_pages_large_files(isolated_settings, monkeypatch):
    monkeypatch.setattr(isolated_settings, "max_read_chars", 50)
    (tools.workspace_root() / "big.txt").write_text("".join(f"line {i:03}\n" for i in range(1, 21)))

    first = read_file.invoke({"path": "big.txt"})
    assert first.startswith("line 001") and "start_line=6" in first
    assert read_file.invoke({"path": "big.txt", "start_line": 6}).startswith("line 006")


def test_list_files_skips_venvs_and_caches():
    root = tools.workspace_root()
    for rel in ["app.py", "pkg/mod.py", ".sandbox-venv/bin/python", "pkg/__pycache__/mod.pyc"]:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("")
    assert list_files.invoke({}).splitlines() == ["app.py", "pkg/mod.py"]


def test_podman_cmd_is_hardened_and_offline_by_default():
    cmd = build_podman_cmd("pytest", network=False, container_name="c1")
    for flag in ["--cap-drop=ALL", "--read-only", "--network=none", "--userns=keep-id", "--name"]:
        assert flag in cmd
    assert "--network=none" not in build_podman_cmd("pip install x", network=True, container_name="c1")


def test_timeout_kills_container(isolated_settings, monkeypatch):
    monkeypatch.setattr(isolated_settings, "podman_timeout_sec", 0.01)
    calls = []

    class SlowProc:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(10)

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return self.returncode

    async def fake_exec(*cmd, **kwargs):
        calls.append(cmd)
        return SlowProc()

    monkeypatch.setattr(tools.asyncio, "create_subprocess_exec", fake_exec)
    out = asyncio.run(run_in_podman.ainvoke({"command": "sleep 100"}))

    assert "timed out" in out
    assert calls[1][:2] == ("podman", "kill") and calls[1][2] == calls[0][calls[0].index("--name") + 1]


@pytest.mark.parametrize("name", [".env", ".env.local", "certs/server.pem", "tls.key"])
def test_read_file_blocks_secret_files(name):
    target = tools.workspace_root() / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("SECRET=1")
    assert "secrets" in read_file.invoke({"path": name})


def test_read_file_allows_env_example_but_not_symlinked_secret():
    root = tools.workspace_root()
    (root / ".env.example").write_text("SECRET=change-me")
    (root / ".env").write_text("SECRET=real")
    (root / "settings.txt").symlink_to(root / ".env")

    assert read_file.invoke({"path": ".env.example"}) == "SECRET=change-me"
    assert "secrets" in read_file.invoke({"path": "settings.txt"})


def _search_fixture():
    root = tools.workspace_root()
    files = {
        "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        "backend/app/auth.py": "def login():\n    return FastAPI\n",
        "frontend/src/api.ts": "const FastAPI = 'x'\n",
        "frontend/node_modules/lib/index.js": "FastAPI\n",
        ".env": "FASTAPI_KEY=secret\n",
        "blob.bin": "FastAPI\0\0",
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


def test_search_files_finds_lines_and_skips_ignored_secret_and_binary_files():
    _search_fixture()

    out = search_files.invoke({"pattern": "fastapi", "ignore_case": True})

    assert out.splitlines() == [
        "backend/app/auth.py:2: return FastAPI",
        "backend/app/main.py:1: from fastapi import FastAPI",
        "backend/app/main.py:2: app = FastAPI()",
        "frontend/src/api.ts:1: const FastAPI = 'x'",
        "[4 matches in 3 files]",
    ]


def test_search_files_path_glob_and_errors():
    _search_fixture()

    frontend_only = search_files.invoke({"pattern": "FastAPI", "path": "frontend"})
    assert frontend_only.startswith("frontend/src/api.ts:1:")
    assert "api.ts" not in search_files.invoke({"pattern": "FastAPI", "glob": "*.py"})
    assert search_files.invoke({"pattern": "nothing-here"}) == "No matches for 'nothing-here'."
    assert "invalid regex" in search_files.invoke({"pattern": "("})
    with pytest.raises(ValueError):
        search_files.invoke({"pattern": "x", "path": "../"})


def test_search_files_caps_results():
    (tools.workspace_root() / "many.txt").write_text("hit\n" * 500)
    out = search_files.invoke({"pattern": "hit"}).splitlines()
    assert len(out) == tools.MAX_SEARCH_RESULTS + 1 and "narrow the search" in out[-1]
