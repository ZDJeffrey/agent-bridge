from __future__ import annotations

import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from agent_bridge import envs, state, worktree
from agent_bridge.adapters import AdapterRequest, load_adapter
from agent_bridge.behaviors import (
    DIFF_SANITIZE_LINE_THRESHOLD,
    BehaviorSpec,
    get_behavior,
    resolve_effort,
)
from agent_bridge.errors import BridgeError
from agent_bridge.logger import init_logger

logger = init_logger(__name__)

NEEDS_APPROVAL_RE = re.compile(
    r"^[ \t]*\[NEEDS_APPROVAL\][ \t]*:?[ \t]*(.+?)(?=^[ \t]*\[[A-Z_]+\]|\Z)",
    re.S | re.I | re.M,
)
STATUS_RE = re.compile(r"^[ \t]*\[STATUS\][ \t]*:?(?:[ \t]+|[ \t]*\r?\n[ \t]*)([A-Z_]+)", re.M | re.I)


@dataclass(frozen=True)
class RunOutcome:
    adapter: str
    behavior: str
    model: str
    effort: str
    cwd: Path
    created_branch: str
    round_no: int
    max_rounds: int
    session_id: str
    needs_approval: str
    answer: str
    changed_files: int
    changed_lines: int
    shortstat: str
    trace_path: Path
    violations: list[str]
    elapsed_seconds: float


def extract_approval_request(answer: str) -> str:
    matched = NEEDS_APPROVAL_RE.search(answer)
    if not matched:
        return ""
    body = matched.group(1).strip()
    first_token = body.splitlines()[0].strip().rstrip(".。") if body else ""
    if not body or first_token.upper() in ("NONE", "N/A", "无", "NO"):
        return ""
    return body


def extract_reported_status(answer: str) -> str:
    matched = STATUS_RE.search(answer)
    return matched.group(1).upper() if matched else ""


def compose_task_prompt(
    spec: BehaviorSpec,
    cwd: Path,
    task_text: str,
    *,
    is_resume: bool,
    diff_attachment: str = "",
) -> str:
    header = spec.followup_contract if is_resume and spec.followup_contract else spec.contract
    sections = [header]
    if not is_resume:
        sections.append(f"Working Directory: {cwd}")
    sections.append(f"Task Specification:\n{task_text.strip()}")
    if diff_attachment:
        sections.append(diff_attachment.strip())
    return "\n\n".join(s for s in sections if s).strip()


def execute_task(
    *,
    to_platform: str,
    behavior_name: str,
    cwd: Path,
    task_text: str,
    model: str = "",
    explicit_effort: str | None = None,
    escalate: bool = False,
    user_approved_max: bool = False,
    new_worktree_slug: str | None = None,
    allow_dirty: bool = False,
    access_override: str | None = None,
    ephemeral: bool | None = None,
    diff_base: str | None = None,
    no_diff: bool = False,
    timeout_seconds: float | None = None,
    force_cooldown: bool = False,
    resume_session_id: str | None = None,
) -> RunOutcome:
    if envs.is_bridge_active():
        raise BridgeError(
            "Cross-platform loop fuse triggered: AGENT_BRIDGE_ACTIVE=1 is set in this child process. "
            "Use your platform's native internal subagents instead of re-invoking agent-bridge.",
            5,
        )
    if not task_text.strip():
        raise BridgeError("Task text cannot be empty", 1)

    adapter = load_adapter(to_platform)
    round_no = 1
    created_branch = ""
    target_cwd = cwd.expanduser().resolve()
    tracked_access: str | None = None

    if resume_session_id:
        record = state.get_session(to_platform, resume_session_id)
        if record is not None:
            if behavior_name and behavior_name != record.behavior:
                raise BridgeError(
                    f"Session {to_platform}:{resume_session_id} is tracked with behavior {record.behavior!r}; cannot override to {behavior_name!r}",
                    1,
                )
            if access_override and record.access and access_override != record.access:
                raise BridgeError(
                    f"Session {to_platform}:{resume_session_id} is tracked with access {record.access!r}; cannot widen or change to {access_override!r}",
                    1,
                )
            behavior_name = record.behavior
            target_cwd = Path(record.cwd).resolve()
            if not model and record.model not in adapter.retired_models:
                model = record.model
            if not explicit_effort and not escalate and record.effort:
                explicit_effort = record.effort
            if record.access:
                if record.access not in ("read", "write"):
                    raise BridgeError(
                        f"Corrupt tracked access {record.access!r} for session {to_platform}:{resume_session_id}",
                        1,
                    )
                tracked_access = record.access
            round_no = record.rounds + 1
        elif not behavior_name:
            raise BridgeError(
                f"Session {to_platform}:{resume_session_id} not found in local state; specify --behavior and --cwd explicitly.",
                1,
            )

    if not target_cwd.is_dir():
        raise BridgeError(f"Workspace directory does not exist: {target_cwd}", 1)

    spec = get_behavior(behavior_name)
    if round_no > spec.max_rounds:
        raise BridgeError(
            f"Behavior {spec.name!r} allows at most {spec.max_rounds} round(s); session {resume_session_id} already completed {round_no - 1} round(s). "
            "Synthesize or take over directly in the host coordinator instead of looping.",
            1,
        )

    access = tracked_access if tracked_access is not None else spec.access
    if access_override is not None:
        if access_override not in ("read", "write"):
            raise BridgeError(f"Invalid access {access_override!r}; expected 'read' or 'write'", 1)
        access = access_override  # type: ignore[assignment]

    effort = resolve_effort(
        spec,
        explicit_effort=explicit_effort,
        escalate=escalate,
        user_approved_max=user_approved_max,
    )
    resolved_model = model or adapter.default_model(spec.name)
    use_ephemeral = spec.default_ephemeral if ephemeral is None else ephemeral
    if resume_session_id:
        use_ephemeral = False
    if new_worktree_slug and resume_session_id:
        raise BridgeError("Cannot combine --new-worktree with --resume", 1)

    run_stamp = f"{to_platform}-{spec.name}-{int(time.time() * 1000)}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    logs_base = envs.log_dir()
    trace_path = logs_base / f"{run_stamp}.jsonl"
    stderr_path = logs_base / f"{run_stamp}.stderr.log"
    timeout = timeout_seconds if timeout_seconds is not None else envs.default_timeout_seconds()
    lock_root = worktree.workspace_lock_root(target_cwd)

    slot_id, round_no = state.acquire_slot(
        to_platform,
        spec.name,
        lock_root,
        access=access,
        timeout_seconds=timeout,
        resume_session_id=resume_session_id,
        max_rounds=spec.max_rounds,
        force_cooldown=force_cooldown,
        check_cwd_conflict=not bool(new_worktree_slug),
        pending_worktree=bool(new_worktree_slug),
    )

    created_worktree: Path | None = None
    try:
        if new_worktree_slug:
            target_cwd, created_branch = worktree.create_isolated_worktree(target_cwd, new_worktree_slug)
            created_worktree = target_cwd
            state.update_slot_cwd(slot_id, worktree.workspace_lock_root(target_cwd))
            logger.info("Created isolated git worktree %s (branch %s)", target_cwd, created_branch)
        elif access == "write" and not resume_session_id:
            worktree.ensure_clean_write_target(target_cwd, allow_dirty=allow_dirty)

        before_snap = worktree.take_snapshot(target_cwd)
        diff_attachment = ""
        if spec.attach_diff and not no_diff and not resume_session_id:
            diff_attachment = worktree.collect_review_diff(target_cwd, diff_base)

        prompt = compose_task_prompt(
            spec,
            target_cwd,
            task_text,
            is_resume=bool(resume_session_id),
            diff_attachment=diff_attachment,
        )
    except BaseException as exc:
        state.release_slot_failure(slot_id, adapter=to_platform, reason=str(exc), record_cooldown=False)
        if created_worktree is not None and created_worktree.is_dir():
            worktree.remove_isolated_worktree(created_worktree, force=True)
        raise

    started = time.time()
    logger.info(
        "Dispatching %s (%s) -> model=%s effort=%s access=%s cwd=%s trace=%s",
        to_platform,
        spec.name,
        resolved_model,
        effort,
        access,
        target_cwd,
        trace_path,
    )
    try:
        resp = adapter.invoke(
            AdapterRequest(
                cwd=target_cwd,
                prompt=prompt,
                behavior=spec.name,
                access=access,  # type: ignore[arg-type]
                model=resolved_model,
                effort=effort,
                ephemeral=use_ephemeral,
                resume_session=resume_session_id,
                timeout_seconds=timeout,
                trace_path=trace_path,
                stderr_path=stderr_path,
            )
        )
    except BaseException as exc:
        is_bridge_err = isinstance(exc, BridgeError)
        record_cooldown = (exc.exit_code == 2) if is_bridge_err else True
        prestart_or_config = (is_bridge_err and exc.exit_code == 1) or not trace_path.exists()
        state.release_slot_failure(slot_id, adapter=to_platform, reason=str(exc), record_cooldown=record_cooldown)
        if created_worktree is not None and created_worktree.is_dir() and prestart_or_config:
            worktree.remove_isolated_worktree(created_worktree, force=True)
        raise

    elapsed = time.time() - started
    try:
        after_snap = worktree.take_snapshot(target_cwd)
        diff_info = worktree.summarize_diff(target_cwd) if access == "write" else worktree.DiffSummary(0, 0, "")
    except BaseException as exc:
        state.release_slot_failure(slot_id, adapter=to_platform, reason=str(exc), record_cooldown=False)
        raise

    state.release_slot_success(
        slot_id,
        adapter=to_platform,
        session_id=resp.session_id,
        behavior=spec.name,
        access=access,
        cwd=target_cwd,
        model=resp.model_used,
        effort=resp.effort_used,
        round_no=round_no,
    )

    violations: list[str] = []
    if access == "read":
        violations = worktree.snapshot_violations(before_snap, after_snap)
    elif (before_snap.head and after_snap.head != before_snap.head) or (before_snap.branch != after_snap.branch):
        violations.append(
            f"Write task unexpectedly created a git commit or switched branch "
            f"({before_snap.head[:8]}@{before_snap.branch or 'detached'} -> "
            f"{after_snap.head[:8]}@{after_snap.branch or 'detached'})"
        )

    needs_approval = extract_approval_request(resp.answer)

    return RunOutcome(
        adapter=to_platform,
        behavior=spec.name,
        model=resp.model_used,
        effort=resp.effort_used,
        cwd=target_cwd,
        created_branch=created_branch,
        round_no=round_no,
        max_rounds=spec.max_rounds,
        session_id=resp.session_id,
        needs_approval=needs_approval,
        answer=resp.answer,
        changed_files=diff_info.changed_files,
        changed_lines=diff_info.changed_lines,
        shortstat=diff_info.shortstat,
        trace_path=trace_path,
        violations=violations,
        elapsed_seconds=elapsed,
    )


def format_receipt(outcome: RunOutcome) -> str:
    """Format a compact, cognitive-firewalled receipt for the host coordinator stdout."""
    reported_status = extract_reported_status(outcome.answer)
    if outcome.needs_approval:
        status_tag = "NEEDS_APPROVAL"
    elif outcome.violations:
        status_tag = "GUARDRAIL_WARNING"
    elif reported_status == "FAILED":
        status_tag = "MODEL_FAILED"
    elif reported_status == "PARTIAL":
        status_tag = "PARTIAL"
    else:
        status_tag = "OK"
    lines = [
        f"=== AGENT-BRIDGE RECEIPT [{status_tag}] ===",
        f"Target: {outcome.adapter} | Model: {outcome.model} | Effort: {outcome.effort} | Behavior: {outcome.behavior} (round {outcome.round_no}/{outcome.max_rounds}) | Elapsed: {outcome.elapsed_seconds:.1f}s",
        f"Workspace: {outcome.cwd}" + (f" (branch: {outcome.created_branch})" if outcome.created_branch else ""),
    ]
    if outcome.session_id:
        lines.append(f"Session: {outcome.adapter}:{outcome.session_id}")
    if outcome.changed_files or outcome.changed_lines:
        lines.append(
            f"Diff: {outcome.changed_files} file(s), {outcome.changed_lines} changed line(s)"
            + (f" ({outcome.shortstat})" if outcome.shortstat else "")
        )
    lines.append(f"Raw Trace (inspect only on failure): {outcome.trace_path}")

    if outcome.needs_approval:
        next_step = (
            "resume this session."
            if outcome.session_id and outcome.round_no < outcome.max_rounds
            else "start a fresh `run` after authorization (session cannot be resumed)."
        )
        lines.append(
            f"\n[ACTION_REQUIRED: SINGLE-WINDOW APPROVAL]\n{outcome.needs_approval}\n"
            f"-> Review validity first. If genuinely needed, ask the user in the host window, execute or authorize it, then {next_step}"
        )
    if outcome.changed_lines > DIFF_SANITIZE_LINE_THRESHOLD:
        lines.append(
            f"\n[ACTION_REQUIRED: B5 DIFF SANITIZE & VERIFY]\n"
            f"Diff exceeds {DIFF_SANITIZE_LINE_THRESHOLD} lines ({outcome.changed_lines} lines). Spawn a native Antigravity subagent "
            f"(inherit[Neon] / pro / flash) in {outcome.cwd} to strip unwarranted defensive branches/shims, run ruff + tests, and return <=30-line summary before merging."
        )
    if outcome.violations:
        lines.append("\n[GUARDRAIL VIOLATIONS]\n" + "\n".join(f"- {v}" for v in outcome.violations))

    lines.append("\n--- RAW ENGINEERING TELEMETRY (DO NOT FORWARD VERBATIM TO USER OR FEISHU; SYNTHESIZE FIRST) ---")
    lines.append(outcome.answer)
    return "\n".join(lines)
