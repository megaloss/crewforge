"""Sandbox profiles: which image and limits `run_in_podman` uses.

Profiles live in `sandbox/profiles.yaml` (SANDBOX_PROFILES). A role lists the profiles it may use in
its front matter (`sandbox_profiles: [python, android]`, the first is its default); without that list a
role gets the file's first profile. The model only picks a profile name, never an image.
"""

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .config import settings

PROFILE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
SIZE_RE = re.compile(r"^\d+[kmg]?$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
DEFAULT_PROFILE = "default"


class SandboxProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = ""  # shown to the model in the run_in_podman tool description
    image: str | None = None  # None: PODMAN_IMAGE
    memory: str = "512m"
    cpus: float = Field(default=1, gt=0)
    pids: int = Field(default=128, ge=16)
    tmpfs: str = "256m"  # size of the writable /tmp
    timeout: int | None = Field(default=None, ge=1)  # seconds; None: PODMAN_TIMEOUT_SEC
    venv: str | None = None  # persistent Python venv; None: SANDBOX_VENV, "" disables it
    setup: str = ""  # shell snippet run before every command, e.g. to seed a writable cache
    env: dict[str, str] = {}

    @field_validator("memory", "tmpfs")
    @classmethod
    def _size(cls, value: str) -> str:
        if not SIZE_RE.match(value):
            raise ValueError("expected a size like 512m or 4g")
        return value

    @field_validator("image")
    @classmethod
    def _image(cls, value: str | None) -> str | None:
        if value is not None and not IMAGE_RE.match(value):
            raise ValueError("expected an image reference like python:3.12-slim")
        return value

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        bad = [k for k in value if not ENV_NAME_RE.match(k)]
        if bad:
            raise ValueError(f"invalid variable names {bad}")
        return {k: str(v) for k, v in value.items()}

    @property
    def resolved_image(self) -> str:
        return self.image or settings.podman_image

    @property
    def resolved_timeout(self) -> float:
        return self.timeout or settings.podman_timeout_sec

    @property
    def resolved_venv(self) -> str:
        return settings.sandbox_venv if self.venv is None else self.venv.strip()

    @property
    def local_only(self) -> bool:
        """Built with scripts/sandbox-images.sh; never pulled from a registry."""
        return self.resolved_image.startswith("localhost/")


def load_profiles(path: Path | None = None) -> tuple[dict[str, SandboxProfile], list[str]]:
    """(profiles, errors). Without the file, one `default` profile built from the PODMAN_* settings."""
    path = path or settings.sandbox_profiles_file
    if not path.exists():
        return {DEFAULT_PROFILE: SandboxProfile()}, []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        return {}, [f"{path}: invalid YAML: {exc}"]
    if not isinstance(data, dict) or not data:
        return {}, [f"{path}: expected a mapping of profile name -> settings"]
    profiles: dict[str, SandboxProfile] = {}
    errors: list[str] = []
    for name, spec in data.items():
        if not isinstance(name, str) or not PROFILE_NAME_RE.match(name):
            errors.append(f"{path}: profile names must be lowercase (letters, digits, - and _), got {name!r}")
            continue
        try:
            profiles[name] = SandboxProfile.model_validate(spec or {})
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or name}: {e['msg']}" for e in exc.errors())
            errors.append(f"{path}: {name}: {problems}")
    return profiles, errors
