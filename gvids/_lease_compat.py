"""Stand-ins for the gflow-cli modules the vendored profile_lease.py imports."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from . import paths
from .errors import GvidsError

GEMINI_PROFILE = "__gvids_reserved__"


def is_reserved_profile_dir(_p: Path) -> bool:
    return False


def emit_owner_evidence_read(*, valid: bool) -> None:  # diagnostics hook, unused here
    return None


class CommandHasher:
    __slots__ = ("_key",)

    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)

    def identity(self, value: str) -> str:
        return hmac.new(self._key, value.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class OwnerEvidence:
    pid: int
    process_start_time: float
    profile_identity: str
    owner_token_identity: str


class ConfigurationError(GvidsError):
    def __init__(self, detail: str = "", remediation_hint: str = "") -> None:
        super().__init__("config", detail, exit_code=11, next_action=remediation_hint)


class ProfileLockedError(GvidsError):
    owner_evidence: OwnerEvidence | None = None

    def __init__(self, detail: str = "", remediation_hint: str = "") -> None:
        super().__init__("profile.locked", detail, exit_code=11, retryable=True, next_action=remediation_hint)


class SecurityError(GvidsError):
    def __init__(self, detail: str = "", remediation_hint: str = "") -> None:
        super().__init__("security", detail, exit_code=13, next_action=remediation_hint)


@dataclass
class _Settings:
    home: Path
    lease_wait_seconds: float


def get_settings() -> _Settings:
    return _Settings(home=paths.home(), lease_wait_seconds=float(os.environ.get("GVIDS_LEASE_WAIT_SECONDS") or 0))


def locks_dir(_home: Path | None = None) -> Path:
    return paths.locks_dir()
