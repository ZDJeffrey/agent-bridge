from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from agent_bridge.errors import BridgeError

BRIDGE_ACTIVE_VAR = "AGENT_BRIDGE_ACTIVE"

HOST_SESSION_VARS: tuple[str, ...] = (
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "CODEX_SANDBOX",
)


def is_bridge_active() -> bool:
    return bool(os.environ.get(BRIDGE_ACTIVE_VAR))


def state_dir() -> Path:
    override = os.environ.get("AGENT_BRIDGE_STATE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "agent-bridge"


def log_dir() -> Path:
    override = os.environ.get("AGENT_BRIDGE_LOG_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return Path(tempfile.gettempdir()) / "agent-bridge-logs"


def worktree_root() -> Path:
    override = os.environ.get("AGENT_BRIDGE_WORKTREE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".cache" / "agent-bridge" / "worktrees"


def codex_bin_override() -> str | None:
    val = os.environ.get("CODEX_BIN", "").strip()
    return val or None


def nvm_bin_override() -> Path | None:
    val = os.environ.get("NVM_BIN", "").strip()
    if not val:
        return None
    try:
        return Path(val).expanduser()
    except RuntimeError:
        return None


def nvm_dir() -> Path:
    val = os.environ.get("NVM_DIR", "").strip()
    if not val:
        return Path.home() / ".nvm"
    try:
        return Path(val).expanduser()
    except RuntimeError:
        return Path(os.devnull) / "invalid-nvm-dir"


def workspace_scratch_dir(cwd: Path) -> Path:
    """Return a deterministic persistent scratch directory for a workspace."""
    resolved = cwd.resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    name = resolved.name or "workspace"
    return log_dir() / "scratch" / f"{name}-{digest}"


def max_concurrency() -> int:
    raw = os.environ.get("AGENT_BRIDGE_MAX_CONCURRENCY", "3").strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise BridgeError(f"Invalid AGENT_BRIDGE_MAX_CONCURRENCY={raw!r}; expected positive integer", 1) from exc
    if value < 1:
        raise BridgeError(f"AGENT_BRIDGE_MAX_CONCURRENCY must be >= 1, got {value}", 1)
    return value


def cooldown_seconds() -> float:
    raw = os.environ.get("AGENT_BRIDGE_COOLDOWN_SECONDS", "300").strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise BridgeError(f"Invalid AGENT_BRIDGE_COOLDOWN_SECONDS={raw!r}; expected non-negative float", 1) from exc
    if value < 0:
        raise BridgeError(f"AGENT_BRIDGE_COOLDOWN_SECONDS must be >= 0, got {value}", 1)
    return value


def default_timeout_seconds() -> float:
    raw = os.environ.get("AGENT_BRIDGE_TIMEOUT_SECONDS", "1800").strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise BridgeError(f"Invalid AGENT_BRIDGE_TIMEOUT_SECONDS={raw!r}; expected positive float", 1) from exc
    if value <= 0:
        raise BridgeError(f"AGENT_BRIDGE_TIMEOUT_SECONDS must be > 0, got {value}", 1)
    return value


def sanitized_child_env(prepend_path_dir: Path | None = None) -> dict[str, str]:
    """Return child process environment stripped of host session markers and tagged with active fuse."""
    env = dict(os.environ)
    for key in HOST_SESSION_VARS:
        env.pop(key, None)
    env[BRIDGE_ACTIVE_VAR] = "1"
    if prepend_path_dir is not None:
        head = str(prepend_path_dir)
        if os.pathsep not in head:
            existing = env.get("PATH") or os.defpath
            parts = [p for p in existing.split(os.pathsep) if p and p != head]
            env["PATH"] = os.pathsep.join([head, *parts])
    return env
