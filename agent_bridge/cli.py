from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from agent_bridge import protocol, state, worktree
from agent_bridge.adapters import ADAPTER_REGISTRY, load_adapter
from agent_bridge.behaviors import BEHAVIORS, EFFORT_LADDER
from agent_bridge.errors import BridgeError


def _read_task_input(task: str | None, task_file: str | None) -> str:
    if task and task_file:
        raise BridgeError("Specify either --task or --task-file, not both", 1)
    if task_file:
        path = Path(task_file).expanduser()
        if not path.is_file():
            raise BridgeError(f"Task file not found: {path}", 1)
        return path.read_text(encoding="utf-8")
    if task:
        return task
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise BridgeError("Provide task specification via --task-file, --task, or stdin", 1)


def _cmd_run(args: argparse.Namespace) -> int:
    task_text = _read_task_input(args.task, args.task_file)
    outcome = protocol.execute_task(
        to_platform=args.to,
        behavior_name=args.behavior,
        cwd=Path(args.cwd),
        task_text=task_text,
        model=args.model or "",
        explicit_effort=args.effort,
        escalate=args.escalate,
        user_approved_max=args.user_approved_max,
        new_worktree_slug=args.new_worktree,
        allow_dirty=args.allow_dirty,
        access_override=args.access,
        ephemeral=True if args.ephemeral else (False if args.persist else None),
        diff_base=args.diff,
        no_diff=args.no_diff,
        timeout_seconds=args.timeout,
        force_cooldown=args.force_cooldown,
    )
    print(protocol.format_receipt(outcome))
    return _outcome_exit_code(outcome)


def _outcome_exit_code(outcome: protocol.RunOutcome) -> int:
    if outcome.violations:
        return 3
    if not outcome.needs_approval and protocol.extract_reported_status(outcome.answer) in ("FAILED", "PARTIAL"):
        return 2
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    raw = args.session.strip()
    if ":" in raw:
        to_platform, _, session_id = raw.partition(":")
    else:
        to_platform, session_id = args.to, raw
    if not session_id:
        raise BridgeError(f"Invalid session identifier: {args.session!r}", 1)

    task_text = _read_task_input(args.task, args.task_file)
    outcome = protocol.execute_task(
        to_platform=to_platform,
        behavior_name=args.behavior or "",
        cwd=Path(args.cwd) if args.cwd else Path.cwd(),
        task_text=task_text,
        model=args.model or "",
        explicit_effort=args.effort,
        escalate=args.escalate,
        user_approved_max=args.user_approved_max,
        access_override=args.access,
        timeout_seconds=args.timeout,
        force_cooldown=args.force_cooldown,
        resume_session_id=session_id,
    )
    print(protocol.format_receipt(outcome))
    return _outcome_exit_code(outcome)


def _cmd_status(_args: argparse.Namespace) -> int:
    current = state.read_status_summary()
    adapters_health: dict[str, dict[str, object]] = {}
    for name in sorted(ADAPTER_REGISTRY):
        try:
            adapter = load_adapter(name)
            ok, detail = adapter.check_health()
        except BridgeError as exc:
            ok, detail = False, str(exc)
        adapters_health[name] = {"healthy": ok, "detail": detail}

    payload = {
        "adapters": adapters_health,
        "active_slots": current["active"],
        "cooldowns": current["cooldowns"],
        "tracked_sessions": len(current["sessions"]),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_worktree_create(args: argparse.Namespace) -> int:
    wt_path, branch = worktree.create_isolated_worktree(Path(args.repo), args.slug, args.base)
    print(json.dumps({"worktree": str(wt_path), "branch": branch}, ensure_ascii=False))
    return 0


def _cmd_worktree_remove(args: argparse.Namespace) -> int:
    worktree.remove_isolated_worktree(Path(args.worktree), force=args.force)
    print(json.dumps({"removed": str(Path(args.worktree).resolve())}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-bridge", description="Cross-platform agent delegation bridge")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Dispatch a behavior-typed task to an external platform agent")
    run_p.add_argument("--to", default="codex", choices=sorted(ADAPTER_REGISTRY), help="Target platform adapter")
    run_p.add_argument("--behavior", "-b", required=True, choices=list(BEHAVIORS), help="Atomic collaborative behavior")
    run_p.add_argument("--cwd", default=".", help="Target repository or worktree directory")
    run_p.add_argument("--new-worktree", metavar="SLUG", help="Create and run inside a new isolated git worktree")
    run_p.add_argument(
        "--allow-dirty", action="store_true", help="Allow write behavior in an already-isolated dirty worktree"
    )
    run_p.add_argument("--task-file", help="Path to Markdown/text file specifying task contract")
    run_p.add_argument("--task", help="Inline task string (prefer --task-file for multi-line specs)")
    run_p.add_argument("--model", help="Override target platform model slug")
    run_p.add_argument("--effort", choices=list(EFFORT_LADDER), help="Explicit reasoning effort override")
    run_p.add_argument(
        "--escalate", action="store_true", help="Escalate baseline effort by +1 tier for concurrency/formal invariants"
    )
    run_p.add_argument(
        "--user-approved-max", action="store_true", help="Confirm explicit user approval for max/ultra effort"
    )
    run_p.add_argument("--access", choices=["read", "write"], help="Override default read/write sandbox mode")
    eph_group = run_p.add_mutually_exclusive_group()
    eph_group.add_flag = eph_group.add_argument(
        "--ephemeral", action="store_true", help="Do not persist session history on target platform"
    )
    eph_group.add_argument(
        "--persist", action="store_true", help="Persist session history for desktop visibility & resume"
    )
    run_p.add_argument("--diff", metavar="BASE", help="Git diff base for review behavior (default HEAD)")
    run_p.add_argument("--no-diff", action="store_true", help="Skip automatic git diff attachment in review behavior")
    run_p.add_argument("--timeout", type=float, help="Execution timeout in seconds")
    run_p.add_argument(
        "--force-cooldown", action="store_true", help="Bypass recent failure cooldown after fixing root cause"
    )
    run_p.set_defaults(func=_cmd_run)

    res_p = sub.add_parser("resume", help="Resume an existing persistent session (<platform>:<session_id>)")
    res_p.add_argument("--session", required=True, help="Session key (<platform>:<session_id> or raw <session_id>)")
    res_p.add_argument(
        "--to", default="codex", choices=sorted(ADAPTER_REGISTRY), help="Target platform if omitted from --session"
    )
    res_p.add_argument(
        "--behavior", choices=list(BEHAVIORS), help="Behavior override if session was not locally tracked"
    )
    res_p.add_argument("--cwd", help="Workspace path if session was not locally tracked")
    res_p.add_argument(
        "--access", choices=["read", "write"], help="Access mode override if session was not locally tracked"
    )
    res_p.add_argument("--task-file", help="Follow-up instructions file")
    res_p.add_argument("--task", help="Inline follow-up instructions")
    res_p.add_argument("--model", help="Optional model override")
    res_p.add_argument("--effort", choices=list(EFFORT_LADDER), help="Optional effort override")
    res_p.add_argument("--escalate", action="store_true", help="Escalate baseline effort by +1 tier")
    res_p.add_argument("--user-approved-max", action="store_true", help="Confirm user approval for max/ultra effort")
    res_p.add_argument("--timeout", type=float, help="Execution timeout in seconds")
    res_p.add_argument("--force-cooldown", action="store_true", help="Bypass failure cooldown")
    res_p.set_defaults(func=_cmd_resume)

    st_p = sub.add_parser("status", help="Inspect adapter health, active concurrency slots, and cooldowns")
    st_p.set_defaults(func=_cmd_status)

    wt_c = sub.add_parser("worktree-create", help="Create an isolated git worktree for parallel execution")
    wt_c.add_argument("--repo", default=".", help="Source git repository directory")
    wt_c.add_argument("--slug", required=True, help="Short task identifier slug")
    wt_c.add_argument("--base", default="HEAD", help="Base git ref (default HEAD)")
    wt_c.set_defaults(func=_cmd_worktree_create)

    wt_r = sub.add_parser("worktree-remove", help="Safely remove an isolated git worktree after merge")
    wt_r.add_argument("--worktree", required=True, help="Worktree directory path")
    wt_r.add_argument("--force", action="store_true", help="Discard uncommitted changes and force removal")
    wt_r.set_defaults(func=_cmd_worktree_remove)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except BridgeError as exc:
        print(f"[agent-bridge] ERROR: {exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
