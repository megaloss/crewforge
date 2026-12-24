"""Run a host command for a tool, with a timeout and no leftovers on timeout or Ctrl+C."""

import asyncio
import contextlib
import os
import signal
from pathlib import Path

# After the command exits, background children may keep its pipes open; wait this long, then stop them.
PIPE_GRACE_SEC = 2.0


async def _drain(stream: asyncio.StreamReader, buf: bytearray) -> None:
    while chunk := await stream.read(65536):
        buf.extend(chunk)


def _kill_group(pid: int) -> None:
    # The command runs in its own session, so this also stops everything it spawned. The group
    # outlives its leader while any member is alive, so it is killed even after the command exited.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


async def _exited(proc: asyncio.subprocess.Process) -> None:
    # Not proc.wait(): since Python 3.12 it also waits until the pipes close, which a background
    # child can hold open forever. returncode is set as soon as the command itself exits.
    while proc.returncode is None:
        await asyncio.sleep(0.05)


async def _cleanup(proc: asyncio.subprocess.Process, reads: list[asyncio.Task]) -> None:
    _kill_group(proc.pid)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(_exited(proc), timeout=PIPE_GRACE_SEC)
    # Killing the group closes the pipes; a process that escaped the group must not block us.
    _, pending = await asyncio.wait(reads, timeout=PIPE_GRACE_SEC)
    for task in pending:
        task.cancel()


async def run_command(cmd: list[str], timeout: float, cwd: Path | None = None) -> tuple[int, str, str]:
    """(exit code, stdout, stderr). Raises FileNotFoundError if the binary is missing and
    TimeoutError when `timeout` seconds pass. The whole process group is killed in every case."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    out, err = bytearray(), bytearray()
    reads = [asyncio.ensure_future(_drain(proc.stdout, out)), asyncio.ensure_future(_drain(proc.stderr, err))]
    try:
        await asyncio.wait_for(_exited(proc), timeout=timeout)
        await asyncio.wait(reads, timeout=PIPE_GRACE_SEC)
    finally:
        await asyncio.shield(_cleanup(proc, reads))
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")
