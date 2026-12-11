from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time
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
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    "active": dict(data.get("active") or {}),
                    "cooldowns": dict(data.get("cooldowns") or {}),
                    "sessions": dict(data.get("sessions") or {}),
                }
        except (OSError, ValueError):
            pass
    return {"active": {}, "cooldowns": {}, "sessions": {}}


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


def _prune_dead_active(active: dict[str, Any], max_age: float) -> dict[str, Any]:
    now = time.time()
    kept: dict[str, Any] = {}
    for slot_id, info in active.items():
        if not isinstance(info, dict):
            continue
        pid = int(info.get("pid", 0))
        started = float(info.get("started_at", 0.0))
        if _pid_alive(pid) and (now - started) <= max_age:
            kept[slot_id] = info
    return kept


def acquire_slot(
    adapter: str,
    behavior: str,
    cwd: Path,
    *,
    force_cooldown: bool = False,
) -> str:
    """Check cooldown and concurrency limits, then reserve an execution slot for the current process."""
    base = envs.state_dir()
    limit = envs.max_concurrency()
    cooldown = envs.cooldown_seconds()
    max_age = envs.default_timeout_seconds() + 300.0
    now = time.time()

    with _state_lock(base):
        state = _load_unlocked(base)
        state["active"] = _prune_dead_active(state["active"], max_age)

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

        if len(state["active"]) >= limit:
            running = ", ".join(
                f"{v.get('adapter')}:{v.get('behavior')}@{v.get('cwd')}" for v in state["active"].values()
            )
            raise BridgeError(
                f"Concurrency limit reached ({len(state['active'])}/{limit} active bridge tasks: {running}). "
                "Wait for an active task to finish before dispatching another.",
                2,
            )

        slot_id = f"{os.getpid()}-{int(now * 1000)}"
        state["active"][slot_id] = {
            "pid": os.getpid(),
            "adapter": adapter,
            "behavior": behavior,
            "cwd": str(cwd),
            "started_at": now,
        }
        _save_unlocked(base, state)
        return slot_id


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
) -> None:
    base = envs.state_dir()
    with _state_lock(base):
        state = _load_unlocked(base)
        state["active"].pop(slot_id, None)
        state["cooldowns"].pop(adapter, None)
        if session_id:
            key = f"{adapter}:{session_id}"
            state["sessions"][key] = {
                "adapter": adapter,
                "session_id": session_id,
                "behavior": behavior,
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
            cwd=str(raw["cwd"]),
            model=str(raw.get("model", "")),
            effort=str(raw.get("effort", "")),
            rounds=int(raw.get("rounds", 1)),
            updated_at=float(raw.get("updated_at", 0.0)),
        )


def read_status_summary() -> dict[str, Any]:
    base = envs.state_dir()
    max_age = envs.default_timeout_seconds() + 300.0
    with _state_lock(base):
        state = _load_unlocked(base)
        state["active"] = _prune_dead_active(state["active"], max_age)
        _save_unlocked(base, state)
        return state
