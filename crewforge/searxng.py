"""Lifecycle of the local SearXNG container: started with the app, stopped when the last app exits."""

import asyncio
import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .config import PROJECT_ROOT, settings

log = logging.getLogger(__name__)

SCRIPT = PROJECT_ROOT / "scripts" / "searxng.sh"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
START_TIMEOUT_SEC = 45


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SearxngService:
    """Starts SearXNG in the background at app start and stops it at exit.

    Each running app registers its PID in a small directory, so with several app windows open the
    container is stopped only when the last one exits.
    """

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._registered = False

    @property
    def _url(self):
        return urlparse(settings.searxng_url)

    @property
    def _users_dir(self) -> Path:
        return Path(tempfile.gettempdir()) / f"crewforge-searxng-{self._url.port or 80}"

    @property
    def log_path(self) -> Path:
        return Path(tempfile.gettempdir()) / "crewforge-searxng-start.log"

    def should_manage(self) -> bool:
        uses_searxng = "searxng" in (settings.web_search_engine, settings.web_search_fallback)
        return (
            settings.searxng_manage
            and settings.web_search != "off"
            and uses_searxng
            and self._url.hostname in LOCAL_HOSTS
            and SCRIPT.exists()
        )

    def is_up(self) -> bool:
        try:
            return httpx.get(f"{settings.searxng_url}/healthz", timeout=1).status_code == 200
        except httpx.HTTPError:
            return False

    def _live_users(self) -> list[Path]:
        users = []
        for entry in self._users_dir.glob("*"):
            if entry.name.isdigit() and _pid_alive(int(entry.name)):
                users.append(entry)
            else:
                entry.unlink(missing_ok=True)  # left behind by a crashed app
        return users

    def start_in_background(self) -> None:
        """Register this app and start the container if it isn't serving yet. Does not block."""
        if not self.should_manage():
            return
        self._users_dir.mkdir(exist_ok=True)
        (self._users_dir / str(os.getpid())).touch()
        self._registered = True
        if self.is_up():
            return
        env = {**os.environ, "SEARXNG_PORT": str(self._url.port or 80)}
        with open(self.log_path, "w") as out:
            self._proc = subprocess.Popen(
                [str(SCRIPT), "start"], stdout=out, stderr=subprocess.STDOUT, env=env, start_new_session=True
            )
        log.info("Starting local search engine (SearXNG) in the background.")

    async def wait_ready(self) -> None:
        """If a start is still in progress, wait for it so the first search doesn't fail over needlessly."""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        deadline = time.monotonic() + START_TIMEOUT_SEC
        while proc.poll() is None and time.monotonic() < deadline:
            await asyncio.sleep(0.25)
        if proc.returncode not in (0, None):
            output = self.log_path.read_text(errors="replace") if self.log_path.exists() else ""
            tail = output.strip().splitlines()[-1:]
            log.warning("SearXNG failed to start (%s); see %s", " ".join(tail) or "no output", self.log_path)

    def stop(self) -> None:
        """Unregister this app; stop the container if no other running app uses it."""
        if not self._registered:
            return
        self._registered = False
        (self._users_dir / str(os.getpid())).unlink(missing_ok=True)
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
        if self._live_users():
            return
        try:
            subprocess.run([str(SCRIPT), "stop"], capture_output=True, timeout=30)
            log.info("Stopped local search engine (SearXNG).")
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("Could not stop SearXNG: %s", exc)


searxng_service = SearxngService()
