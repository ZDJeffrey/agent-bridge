from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_bridge import envs
from agent_bridge.errors import BridgeError


@dataclass(frozen=True)
class SessionRecord:
    adapter: str
    session_id: str
    behavior: str
    access: str
    cwd: str
    model: str
    effort: str
    rounds: int
    updated_at: float


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


@contextlib.contextmanager
def _state_lock(base_dir: Path) -> Iterator[None]:
    base_dir.mkdir(parents=True, exist_ok=True)
    lock_file = base_dir / ".bridge.lock"
    with lock_file.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _state_file(base_dir: Path) -> Path:
    return base_dir / "state.json"


def _load_unlocked(base_dir: Path) -> dict[str, Any]:
    path = _state_file(base_dir)
    if not path.exists():
        return {"active": {}, "cooldowns": {}, "sessions": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BridgeError(f"Failed to read bridge state file {path}: {exc}", 1) from exc
    if not isinstance(data, dict):
        raise BridgeError(f"Corrupt bridge state file {path}: expected JSON object", 1)
    return {
        "active": dict(data.get("active") or {}),
        "cooldowns": dict(data.get("cooldowns") or {}),
        "sessions": dict(data.get("sessions") or {}),
    }


def _save_unlocked(base_dir: Path, state: dict[str, Any]) -> None:
    base_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".state-", suffix=".json", dir=base_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(_state_file(base_dir))
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _prune_dead_active(active: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    kept: dict[str, Any] = {}
    for slot_id, info in active.items():
        if not isinstance(info, dict):
            continue
        pid = int(info.get("pid", 0))
        if _pid_alive(pid) and now <= float(info.get("expires_at", 0.0)):
            kept[slot_id] = info
    return kept


def acquire_slot(
    adapter: str,
    behavior: str,
    cwd: Path,
    *,
    access: str = "read",
    timeout_seconds: float | None = None,
    resume_session_id: str | None = None,
    max_rounds: int | None = None,
    force_cooldown: bool = False,
    check_cwd_conflict: bool = True,
    pending_worktree: bool = False,
) -> tuple[str, int]:
    """Check round cap, cooldown, concurrency, and workspace/session exclusion, then reserve an execution slot."""
    base = envs.state_dir()
    limit = envs.max_concurrency()
    cooldown = envs.cooldown_seconds()
    effective_timeout = timeout_seconds if timeout_seconds is not None else envs.default_timeout_seconds()
    now = time.time()
    cwd_str = str(cwd.resolve())
    resume_key = f"{adapter}:{resume_session_id}" if resume_session_id else ""

    with _state_lock(base):
        state = _load_unlocked(base)
        state["active"] = _prune_dead_active(state["active"])

        round_no = 1
        if resume_session_id:
            raw_session = state["sessions"].get(resume_key)
            if isinstance(raw_session, dict):
                round_no = int(raw_session.get("rounds", 1)) + 1
            if max_rounds is not None and round_no > max_rounds:
                raise BridgeError(
                    f"Behavior {behavior!r} allows at most {max_rounds} round(s); session {resume_session_id} already completed {round_no - 1} round(s). "
                    "Synthesize or take over directly in the host coordinator instead of looping.",
                    1,
                )

        recent = state["cooldowns"].get(adapter)
        if isinstance(recent, dict) and cooldown > 0 and not force_cooldown:
            elapsed = now - float(recent.get("at", 0.0))
            if 0 <= elapsed < cooldown:
                remaining = int(cooldown - elapsed)
                reason = recent.get("reason", "unknown error")
                raise BridgeError(
                    f"Adapter {adapter!r} failed {int(elapsed)}s ago ({reason}). "
                    f"Cooldown active for {remaining}s more to prevent rate-limit/account risk; inspect cause before retrying.",
                    2,
                )

        if check_cwd_conflict:
            for v in state["active"].values():
                if not v.get("pending_worktree") and v.get("cwd") == cwd_str:
                    if access == "write" or v.get("access") == "write":
                        raise BridgeError(
                            f"Workspace {cwd_str} already has an active bridge slot ({v.get('adapter')}:{v.get('behavior')}, pid {v.get('pid')}). "
                            "Use `--new-worktree <slug>` or wait for the active task to finish.",
                            2,
                        )

        if resume_key:
            for v in state["active"].values():
                if v.get("resume_session") == resume_key:
                    raise BridgeError(
                        f"Session {resume_key} is already active in another bridge process (pid {v.get('pid')}). "
                        "Wait for the active resume to finish before resuming again.",
                        2,
                    )

        if len(state["active"]) >= limit:
            running = ", ".join(
                f"{v.get('adapter')}:{v.get('behavior')}@{v.get('cwd')}" for v in state["active"].values()
            )
            raise BridgeError(
                f"Concurrency limit reached ({len(state['active'])}/{limit} active bridge tasks: {running}). "
                "Wait for an active task to finish before dispatching another.",
                2,
            )

        slot_id = f"{os.getpid()}-{int(now * 1000)}-{uuid.uuid4().hex[:6]}"
        state["active"][slot_id] = {
            "pid": os.getpid(),
            "adapter": adapter,
            "behavior": behavior,
            "access": access,
            "cwd": cwd_str,
            "pending_worktree": pending_worktree,
            "resume_session": resume_key,
            "started_at": now,
            "expires_at": now + effective_timeout + 300.0,
        }
        _save_unlocked(base, state)
        return slot_id, round_no


def update_slot_cwd(slot_id: str, cwd: Path) -> None:
    base = envs.state_dir()
    with _state_lock(base):
        state = _load_unlocked(base)
        entry = state["active"].get(slot_id)
        if isinstance(entry, dict):
            entry["cwd"] = str(cwd.resolve())
            entry["pending_worktree"] = False
            _save_unlocked(base, state)


def release_slot_success(
    slot_id: str,
    *,
    adapter: str,
    session_id: str,
    behavior: str,
    cwd: Path,
    model: str,
    effort: str,
    round_no: int,
    access: str,
) -> None:
    base = envs.state_dir()
    with _state_lock(base):
        state = _load_unlocked(base)
        slot_info = state["active"].pop(slot_id, None)
        slot_started = float(slot_info.get("started_at", 0.0)) if isinstance(slot_info, dict) else 0.0
        recent_cooldown = state["cooldowns"].get(adapter)
        if isinstance(recent_cooldown, dict) and float(recent_cooldown.get("at", 0.0)) < slot_started:
            state["cooldowns"].pop(adapter, None)
        if session_id:
            key = f"{adapter}:{session_id}"
            state["sessions"][key] = {
                "adapter": adapter,
                "session_id": session_id,
                "behavior": behavior,
                "access": access,
                "cwd": str(cwd),
                "model": model,
                "effort": effort,
                "rounds": round_no,
                "updated_at": time.time(),
            }
        _save_unlocked(base, state)


def release_slot_failure(slot_id: str, *, adapter: str, reason: str, record_cooldown: bool = True) -> None:
    base = envs.state_dir()
    with _state_lock(base):
        state = _load_unlocked(base)
        state["active"].pop(slot_id, None)
        if record_cooldown:
            state["cooldowns"][adapter] = {"at": time.time(), "reason": reason[:240]}
        _save_unlocked(base, state)


def get_session(adapter: str, session_id: str) -> SessionRecord | None:
    base = envs.state_dir()
    with _state_lock(base):
        state = _load_unlocked(base)
        raw = state["sessions"].get(f"{adapter}:{session_id}")
        if not isinstance(raw, dict):
            return None
        return SessionRecord(
            adapter=str(raw.get("adapter", adapter)),
            session_id=str(raw.get("session_id", session_id)),
            behavior=str(raw["behavior"]),
            access=str(raw.get("access", "")),
            cwd=str(raw["cwd"]),
            model=str(raw.get("model", "")),
            effort=str(raw.get("effort", "")),
            rounds=int(raw.get("rounds", 1)),
            updated_at=float(raw.get("updated_at", 0.0)),
        )


def read_status_summary() -> dict[str, Any]:
    base = envs.state_dir()
    with _state_lock(base):
        state = _load_unlocked(base)
        state["active"] = _prune_dead_active(state["active"])
        _save_unlocked(base, state)
        return state
