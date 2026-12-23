"""Workspace path helpers shared by the agent tools."""

import fnmatch
from pathlib import Path

from .config import settings

# Whatever an agent reads is sent to the LLM provider, so secret files are never read.
SECRET_PATTERNS = (".env*", "*.pem", "*.key")
SECRET_ALLOWED = {".env.example", ".env.sample", ".env.template"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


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
