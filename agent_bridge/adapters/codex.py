from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

from agent_bridge import envs
from agent_bridge.adapters import AdapterRequest, AdapterResponse
from agent_bridge.errors import BridgeError

CHATGPT_APP_CODEX = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
NVM_VERSION_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:-(.+))?$")


def _nvm_version_key(version_name: str) -> tuple[int, int, int, int, int, tuple[tuple[int, int, str], ...]]:
    matched = NVM_VERSION_RE.match(version_name)
    if not matched:
        return (0, 0, 0, 0, 0, ())
    pre = matched.group(4)
    if pre is None:
        return (1, int(matched.group(1)), int(matched.group(2)), int(matched.group(3)), 1, ())
    pre_parts = tuple((0, int(seg), "") if seg.isdigit() else (1, 0, seg) for seg in pre.split("."))
    return (1, int(matched.group(1)), int(matched.group(2)), int(matched.group(3)), 0, pre_parts)


def _iter_codex_candidates() -> Iterator[Path]:
    yield Path(CHATGPT_APP_CODEX)
    nvm_bin = envs.nvm_bin_override()
    if nvm_bin is not None:
        yield nvm_bin / "codex"
    nvm_versions_dir = envs.nvm_dir() / "versions" / "node"
    if nvm_versions_dir.is_dir():
        yield from sorted(
            nvm_versions_dir.glob("*/bin/codex"),
            key=lambda p: _nvm_version_key(p.parent.parent.name),
            reverse=True,
        )
    home = Path.home()
    yield from (
        home / ".npm-global" / "bin" / "codex",
        home / ".local" / "bin" / "codex",
        home / ".cargo" / "bin" / "codex",
        home / ".local" / "share" / "pnpm" / "codex",
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
    )


DEFAULT_BEHAVIOR_MODELS: dict[str, str] = {
    "blind-plan": "gpt-6.3-astra",
    "review": "gpt-6.3-astra",
    "core-implement": "gpt-6.3-astra",
    "routine-implement": "gpt-6.1-terra",
    "batch-run": "gpt-6-luna",
}

AUTH_FAILURE_RE = re.compile(r"login|sign.?in|authenticat|unauthori[sz]ed|not logged in|api.?key", re.I)
STDERR_SESSION_RE = re.compile(r"^session id:\s*(\S+)", re.M | re.I)


def _pgid_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    pgid = proc.pid
    if proc.poll() is None or _pgid_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            if proc.poll() is None:
                proc.terminate()
    if proc.poll() is None:
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
    if proc.poll() is None or _pgid_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            if proc.poll() is None:
                proc.kill()
        if proc.poll() is None:
            proc.wait(timeout=2)


def _extract_session_id(trace_path: Path, stderr_path: Path) -> str:
    if trace_path.is_file():
        with trace_path.open(encoding="utf-8", errors="replace") as handle:
            for idx, line in enumerate(handle):
                if idx > 80:
                    break
                stripped = line.strip()
                if not stripped.startswith("{"):
                    continue
                try:
                    event = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    for key in ("thread_id", "session_id", "conversation_id"):
                        val = event.get(key)
                        if isinstance(val, str) and val:
                            return val
    if stderr_path.is_file():
        head = stderr_path.read_text(encoding="utf-8", errors="replace")[:32768]
        matched = STDERR_SESSION_RE.search(head)
        if matched:
            return matched.group(1)
    return ""


def _extract_answer_from_jsonl(trace_path: Path) -> str:
    if not trace_path.is_file():
        return ""
    last_text = ""
    with trace_path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                event = json.loads(stripped)
            except ValueError:
                continue
            item = event.get("item") if isinstance(event, dict) else None
            if isinstance(item, dict) and item.get("type") in ("agent_message", "message"):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    last_text = text.strip()
    return last_text


class CodexAdapter:
    """POSIX (macOS and Linux) native adapter for OpenAI Codex CLI (`codex exec` / `codex exec resume`)."""

    name = "codex"
    retired_models = frozenset({"gpt-6.2-astra", "gpt-6.2-sol"})

    def resolve_binary(self) -> str:
        override = envs.codex_bin_override()
        if override:
            expanded = str(Path(override).expanduser())
            found = shutil.which(expanded) or (expanded if os.access(expanded, os.X_OK) else None)
            if not found:
                raise BridgeError(f"CODEX_BIN={override!r} is not executable", 1)
            return str(Path(found).absolute())

        in_path = shutil.which("codex")
        if in_path:
            return str(Path(in_path).absolute())

        for candidate in _iter_codex_candidates():
            expanded = candidate.expanduser()
            if expanded.is_file() and os.access(expanded, os.X_OK):
                return str(expanded.absolute())

        raise BridgeError(
            "Codex CLI binary not found. Install Codex CLI (npm/nvm/brew/ChatGPT.app) or set CODEX_BIN to the executable path.",
            1,
        )

    def _binary_and_env(self) -> tuple[str, dict[str, str]]:
        binary = self.resolve_binary()
        return binary, envs.sanitized_child_env(prepend_path_dir=Path(binary).absolute().parent)

    def default_model(self, behavior: str) -> str:
        if behavior not in DEFAULT_BEHAVIOR_MODELS:
            raise BridgeError(f"No default Codex model mapping for behavior {behavior!r}", 1)
        return DEFAULT_BEHAVIOR_MODELS[behavior]

    def check_health(self) -> tuple[bool, str]:
        binary, child_env = self._binary_and_env()
        proc = subprocess.run(
            [binary, "login", "status"],
            env=child_env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        detail = proc.stdout.strip() or proc.stderr.strip() or f"exit={proc.returncode}"
        return proc.returncode == 0, f"{binary} ({detail})"

    def invoke(self, req: AdapterRequest) -> AdapterResponse:
        binary, child_env = self._binary_and_env()
        model = req.model or self.default_model(req.behavior)
        sandbox = "workspace-write" if req.access == "write" else "read-only"

        fd, out_name = tempfile.mkstemp(prefix="bridge-codex-out-", suffix=".md")
        os.close(fd)
        out_path = Path(out_name)
        ephemeral_scratch_dir: Path | None = None
        scratch_dir: Path | None = None
        if req.access == "write" and not req.ephemeral:
            scratch_dir = envs.workspace_scratch_dir(req.cwd)
            scratch_dir.mkdir(parents=True, exist_ok=True)

        cmd: list[str] = [binary, "exec"]
        if req.resume_session:
            cmd.append("resume")
        else:
            cmd += ["-s", sandbox]
            if req.access == "write":
                if scratch_dir is None:
                    ephemeral_scratch_dir = Path(tempfile.mkdtemp(prefix="bridge-scratch-"))
                    scratch_dir = ephemeral_scratch_dir
                cmd += ["--add-dir", str(scratch_dir)]

        cmd += [
            "--skip-git-repo-check",
            "-c",
            f"sandbox_mode={json.dumps(sandbox)}",
            "-c",
            'approval_policy="never"',
            "-m",
            model,
            "-c",
            f"model_reasoning_effort={json.dumps(req.effort)}",
            "--json",
            "-o",
            str(out_path),
        ]
        if req.ephemeral and not req.resume_session:
            cmd.append("--ephemeral")
        if req.resume_session:
            cmd.append(req.resume_session)
        cmd.append("-")

        req.trace_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with (
                req.trace_path.open("w", encoding="utf-8") as trace_f,
                req.stderr_path.open("w", encoding="utf-8") as err_f,
            ):
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(req.cwd),
                    env=child_env,
                    stdin=subprocess.PIPE,
                    stdout=trace_f,
                    stderr=err_f,
                    text=True,
                    encoding="utf-8",
                    start_new_session=True,
                )
                is_main = threading.current_thread() is threading.main_thread()
                prev_sigterm = None
                prev_sigint = None
                if is_main:

                    def _handle_signal(_signum: int, _frame: object) -> None:
                        _terminate_process_group(proc)
                        raise BridgeError("Interrupted by signal", 143)

                    prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
                    prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
                try:
                    proc.communicate(req.prompt, timeout=req.timeout_seconds)
                except subprocess.TimeoutExpired as exc:
                    _terminate_process_group(proc)
                    raise BridgeError(
                        f"Codex timed out after {int(req.timeout_seconds)}s (trace: {req.trace_path})",
                        2,
                    ) from exc
                except BaseException:
                    _terminate_process_group(proc)
                    raise
                finally:
                    if is_main:
                        if prev_sigterm is not None:
                            signal.signal(signal.SIGTERM, prev_sigterm)
                        if prev_sigint is not None:
                            signal.signal(signal.SIGINT, prev_sigint)

            if proc.returncode != 0:
                err_tail = req.stderr_path.read_text(encoding="utf-8", errors="replace").strip()[-500:]
                trace_tail = req.trace_path.read_text(encoding="utf-8", errors="replace").strip()[-500:]
                diag = err_tail or trace_tail or "empty output"
                if AUTH_FAILURE_RE.search(diag):
                    raise BridgeError(f"Codex authentication required (run `codex login` in terminal): {diag}", 2)
                raise BridgeError(f"Codex exited with code {proc.returncode}: {diag}", 2)

            answer = out_path.read_text(encoding="utf-8", errors="replace").strip() if out_path.is_file() else ""
            if not answer:
                answer = _extract_answer_from_jsonl(req.trace_path)
        finally:
            out_path.unlink(missing_ok=True)
            if ephemeral_scratch_dir is not None:
                shutil.rmtree(ephemeral_scratch_dir, ignore_errors=True)

        if not answer:
            raise BridgeError(f"Codex returned empty response (see trace: {req.trace_path})", 2)

        session_id = req.resume_session or (
            "" if req.ephemeral else _extract_session_id(req.trace_path, req.stderr_path)
        )
        return AdapterResponse(
            answer=answer,
            session_id=session_id,
            model_used=model,
            effort_used=req.effort,
        )
