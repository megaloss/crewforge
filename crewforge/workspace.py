"""Helpers shared by the agent tools: workspace paths, secret-file checks and output truncation."""

import fnmatch
import re
from pathlib import Path

from .config import settings

# Whatever an agent reads is sent to the LLM provider, so secret files are never read.
SECRET_PATTERNS = (".env*", "*.pem", "*.key")
SECRET_ALLOWED = {".env.example", ".env.sample", ".env.template"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
IGNORED_DIRS = {
    ".git", ".venv", "venv", ".sandbox-venv", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "node_modules", ".tox", ".cache", ".gradle", ".kotlin",
}
# Characters that can rewrite or reorder what a terminal shows (\r, ANSI escapes, bidi overrides,
# zero-width); newline and tab stay.
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def escape_control_chars(text: str) -> str:
    return CONTROL_CHARS_RE.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def truncate_middle(text: str, limit: int) -> str:
    """Keep the start and (mostly) the end of `text`; test summaries live at the end."""
    if len(text) <= limit:
        return text
    marker = f"\n\n... [{len(text) - limit} chars truncated] ...\n\n"
    budget = limit - len(marker)
    if budget <= 0:
        return text[:limit]
    head = budget // 3
    tail = budget - head
    return text[:head] + marker + text[-tail:]


def workspace_root() -> Path:
    root = settings.workspace_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def safe_path(rel_path: str) -> Path:
    """Resolve `rel_path` inside the workspace, rejecting anything that escapes it."""
    root = workspace_root()
    target = (root / rel_path).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"Blocked path outside workspace: {rel_path}")
    return target


def is_secret(path: Path) -> bool:
    name = path.name.lower()
    if name in SECRET_ALLOWED:
        return False
    return any(fnmatch.fnmatch(name, pattern) for pattern in SECRET_PATTERNS)


def _secret_error(path: str) -> str:
    return f"Error: {path} may contain secrets and cannot be read. Use the matching .env.example instead."
