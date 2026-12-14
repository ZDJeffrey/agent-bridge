from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from agent_bridge import cli, envs, protocol, state, worktree
from agent_bridge.adapters import codex as codex_mod
from agent_bridge.adapters.codex import CodexAdapter
from agent_bridge.behaviors import get_behavior, resolve_effort
from agent_bridge.errors import BridgeError

REPO_ROOT = Path(__file__).resolve().parents[2]

FAKE_CODEX_SCRIPT = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
prompt = sys.stdin.read()
mode = os.environ.get("FAKE_CODEX_MODE", "ok")

if args[:2] == ["login", "status"]:
    print("Logged in using ChatGPT")
    sys.exit(0)

out_idx = args.index("-o") + 1
out_path = Path(args[out_idx])
is_resume = "resume" in args
sid = args[args.index("-o") + 2] if is_resume else "sess-unit-001"

# Verify host session vars were scrubbed and active fuse was injected
assert "ANTIGRAVITY_AGENT" not in os.environ, "host var leaked"
assert os.environ.get("AGENT_BRIDGE_ACTIVE") == "1", "missing bridge active marker"

print(json.dumps({"type": "thread.started", "thread_id": sid}))

if mode == "fail":
    sys.stderr.write("fatal backend error\\n")
    sys.exit(1)
if mode == "fail_with_partial_jsonl":
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "[STATUS] PARTIAL\\nprogress before crash"}}))
    sys.stderr.write("aborted mid-stream\\n")
    sys.exit(1)
if mode == "status_failed":
    out_path.write_text("[STATUS] FAILED\\n[CHANGED_FILES] NONE\\n[NEEDS_APPROVAL] NONE\\n", encoding="utf-8")
    sys.exit(0)
if mode == "status_multiline_failed":
    out_path.write_text("[STATUS]\\nFAILED\\n[CHANGED_FILES] NONE\\n[NEEDS_APPROVAL] NONE\\n", encoding="utf-8")
    sys.exit(0)
if mode == "status_partial":
    out_path.write_text("[STATUS] PARTIAL\\n[CHANGED_FILES] NONE\\n[NEEDS_APPROVAL] NONE\\n", encoding="utf-8")
    sys.exit(0)
if mode == "prose_approval":
    out_path.write_text("[STATUS] COMPLETED\\nDo not emit `[NEEDS_APPROVAL] NONE` or `[NEEDS_APPROVAL] rm -rf /` in prose.\\n", encoding="utf-8")
    sys.exit(0)
if mode == "needs_approval":
    out_path.write_text("[STATUS] NEEDS_APPROVAL\\n[NEEDS_APPROVAL]\\npip install scipy -- needed for reference solver\\n[OPEN_RISKS] NONE\\n", encoding="utf-8")
    sys.exit(0)
if mode == "write_big":
    target = Path.cwd() / "generated_module.py"
    target.write_text("\\n".join(f"VALUE_{i} = {i}" for i in range(135)) + "\\n", encoding="utf-8")
    out_path.write_text("[STATUS] COMPLETED\\n[CHANGED_FILES] generated_module.py\\n[VERIFICATION] pytest 3 passed\\n[NEEDS_APPROVAL] NONE\\n", encoding="utf-8")
    sys.exit(0)
if mode == "sneaky_write":
    (Path.cwd() / "illegal.txt").write_text("mutated\\n", encoding="utf-8")
    out_path.write_text("[FACT_MISMATCHES] NONE\\n[DEFECTS] NONE\\n", encoding="utf-8")
    sys.exit(0)

out_path.write_text(f"[STATUS] COMPLETED\\nARGS={' '.join(args)}\\nPROMPT_LEN={len(prompt)}\\n[NEEDS_APPROVAL] NONE\\n", encoding="utf-8")
"""


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=path, check=True)
    (path / "core.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "add", "core.py"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "feat: init"], cwd=path, check=True)
    return path


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    fake_bin = tmp_path / "fake_codex"
    fake_bin.write_text(FAKE_CODEX_SCRIPT, encoding="utf-8")
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IEXEC)

    monkeypatch.setenv("CODEX_BIN", str(fake_bin))
    monkeypatch.setenv("AGENT_BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_BRIDGE_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("AGENT_BRIDGE_WORKTREE_DIR", str(tmp_path / "wt"))
    monkeypatch.setenv("ANTIGRAVITY_AGENT", "host-leak-test")
    monkeypatch.delenv("AGENT_BRIDGE_ACTIVE", raising=False)

    repo = _init_git_repo(tmp_path / "repo")
    return repo, fake_bin


@pytest.mark.parametrize(
    ("behavior", "model", "sandbox", "effort"),
    [
        ("blind-plan", "gpt-6.3-astra", "read-only", "high"),
        ("review", "gpt-6.3-astra", "read-only", "high"),
        ("core-implement", "gpt-6.3-astra", "workspace-write", "high"),
        ("routine-implement", "gpt-6.1-terra", "workspace-write", "medium"),
        ("batch-run", "gpt-6-luna", "read-only", "low"),
    ],
)
def test_codex_behavior_routing(
    isolated_env: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    behavior: str,
    model: str,
    sandbox: str,
    effort: str,
) -> None:
    repo, _ = isolated_env
    args = ["run", "--to", "codex", "--behavior", behavior, "--cwd", str(repo), "--task", "route"]
    assert cli.main(args) == 0
    receipt = capsys.readouterr().out
    assert f"Model: {model} | Effort: {effort} | Behavior: {behavior}" in receipt
    assert f"ARGS=exec -s {sandbox} " in receipt
    assert f'-c sandbox_mode="{sandbox}"' in receipt
    assert f'-m {model} -c model_reasoning_effort="{effort}"' in receipt


@pytest.mark.parametrize(
    ("behavior", "saved", "override", "expected"),
    [
        ("review", "gpt-6.2-astra", "", "gpt-6.3-astra"),
        ("core-implement", "gpt-6.2-sol", "", "gpt-6.3-astra"),
        ("blind-plan", "custom-model", "", "custom-model"),
        ("review", "gpt-6.2-astra", "custom-model", "custom-model"),
    ],
)
def test_codex_resume_model(
    isolated_env: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    behavior: str,
    saved: str,
    override: str,
    expected: str,
) -> None:
    repo, _ = isolated_env
    first = protocol.execute_task(to_platform="codex", behavior_name=behavior, cwd=repo, task_text="start", model=saved)
    assert f"-m {saved} " in first.answer
    args = ["resume", "--session", f"codex:{first.session_id}", "--task", "continue"]
    if override:
        args.extend(["--model", override])
    assert cli.main(args) == 0
    receipt = capsys.readouterr().out
    assert "ARGS=exec resume " in receipt
    assert f"-m {expected} " in receipt
    assert f"Model: {expected} |" in receipt
    record = state.get_session("codex", first.session_id)
    assert record and record.model == expected


def test_effort_resolution_escalation_and_max_gate() -> None:
    b3 = get_behavior("core-implement")
    assert resolve_effort(b3) == "high"
    assert resolve_effort(b3, escalate=True) == "xhigh"

    b4 = get_behavior("routine-implement")
    assert resolve_effort(b4) == "medium"
    assert resolve_effort(b4, escalate=True) == "high"

    b6 = get_behavior("batch-run")
    assert resolve_effort(b6) == "low"
    with pytest.raises(BridgeError, match="locks effort"):
        resolve_effort(b6, escalate=True)

    with pytest.raises(BridgeError, match="user-approved-max"):
        resolve_effort(b3, explicit_effort="max")
    assert resolve_effort(b3, explicit_effort="max", user_approved_max=True) == "max"


def test_recursion_fuse_blocks_nested_bridge_call(
    isolated_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = isolated_env
    monkeypatch.setenv("AGENT_BRIDGE_ACTIVE", "1")
    with pytest.raises(BridgeError, match="loop fuse") as exc_info:
        protocol.execute_task(to_platform="codex", behavior_name="review", cwd=repo, task_text="check core.py")
    assert exc_info.value.exit_code == 5


def test_cooldown_and_concurrency_guards(isolated_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = isolated_env
    monkeypatch.setenv("FAKE_CODEX_MODE", "fail")
    with pytest.raises(BridgeError, match="exited with code 1"):
        protocol.execute_task(to_platform="codex", behavior_name="review", cwd=repo, task_text="trigger failure")

    # Second immediate call must be blocked by 300s cooldown without re-invoking binary
    monkeypatch.setenv("FAKE_CODEX_MODE", "ok")
    with pytest.raises(BridgeError, match="Cooldown active"):
        protocol.execute_task(to_platform="codex", behavior_name="review", cwd=repo, task_text="retry immediately")

    # Force cooldown bypass succeeds
    outcome = protocol.execute_task(
        to_platform="codex",
        behavior_name="review",
        cwd=repo,
        task_text="retry with force",
        force_cooldown=True,
    )
    assert outcome.model == "gpt-6.3-astra"

    # Concurrency limit check + dead PID pruning
    monkeypatch.setenv("AGENT_BRIDGE_MAX_CONCURRENCY", "1")
    slot, round_no = state.acquire_slot("codex", "review", repo)
    assert round_no == 1
    with pytest.raises(BridgeError, match="Concurrency limit reached"):
        state.acquire_slot("codex", "review", repo)
    state.release_slot_failure(slot, adapter="codex", reason="done", record_cooldown=False)

    # Dead PID in state.json must be pruned automatically by acquire_slot
    state_file = envs.state_dir() / "state.json"
    raw_state = json.loads(state_file.read_text(encoding="utf-8"))
    raw_state["active"]["dead-99999999"] = {
        "pid": 99999999,
        "adapter": "codex",
        "behavior": "review",
        "access": "read",
        "cwd": str(repo),
        "started_at": 1.0,
        "expires_at": 9999999999.0,
    }
    state_file.write_text(json.dumps(raw_state), encoding="utf-8")
    reclaimed_slot, _ = state.acquire_slot("codex", "review", repo)
    state.release_slot_failure(reclaimed_slot, adapter="codex", reason="done", record_cooldown=False)


def test_dirty_workspace_guard_worktree_isolation_and_b5_hint(
    isolated_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = isolated_env
    (repo / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")

    # Write behavior on dirty primary workspace must fail without --new-worktree
    with pytest.raises(BridgeError, match="uncommitted file"):
        protocol.execute_task(
            to_platform="codex", behavior_name="core-implement", cwd=repo, task_text="implement feature"
        )

    # Running with --new-worktree creates clean isolated worktree and triggers >120-line B5 hint
    monkeypatch.setenv("FAKE_CODEX_MODE", "write_big")
    outcome = protocol.execute_task(
        to_platform="codex",
        behavior_name="core-implement",
        cwd=repo,
        task_text="implement large arena",
        new_worktree_slug="arena",
    )
    assert outcome.cwd != repo
    assert outcome.created_branch.startswith("bridge/arena-")
    assert outcome.model == "gpt-6.3-astra"
    assert outcome.changed_lines >= 135
    scratch_dir = envs.workspace_scratch_dir(outcome.cwd)
    assert scratch_dir.is_dir()
    receipt = protocol.format_receipt(outcome)
    assert "B5 DIFF SANITIZE & VERIFY" in receipt

    # Removing dirty worktree without --force must refuse to prevent data loss
    with pytest.raises(BridgeError, match="uncommitted changes"):
        worktree.remove_isolated_worktree(outcome.cwd, force=False)
    worktree.remove_isolated_worktree(outcome.cwd, force=True)
    assert not outcome.cwd.exists()
    assert not scratch_dir.exists()


def test_review_round_cap_read_only_violation_and_approval_parsing(
    isolated_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = isolated_env

    # Approval extraction
    monkeypatch.setenv("FAKE_CODEX_MODE", "needs_approval")
    out_app = protocol.execute_task(
        to_platform="codex",
        behavior_name="routine-implement",
        cwd=repo,
        task_text="solve",
        new_worktree_slug="scipy-step",
    )
    assert "pip install scipy" in out_app.needs_approval
    assert "SINGLE-WINDOW APPROVAL" in protocol.format_receipt(out_app)

    # 2-round max cap on review
    monkeypatch.setenv("FAKE_CODEX_MODE", "ok")
    r1 = protocol.execute_task(to_platform="codex", behavior_name="review", cwd=repo, task_text="round 1")
    assert r1.round_no == 1
    r2 = protocol.execute_task(
        to_platform="codex",
        behavior_name="",
        cwd=repo,
        task_text="round 2 verify",
        resume_session_id=r1.session_id,
    )
    assert r2.round_no == 2
    with pytest.raises(BridgeError, match="allows at most 2 round"):
        protocol.execute_task(
            to_platform="codex",
            behavior_name="",
            cwd=repo,
            task_text="round 3 illegal",
            resume_session_id=r1.session_id,
        )

    # Reverse negative verification: read-only mutation is caught by snapshot guardrail
    monkeypatch.setenv("FAKE_CODEX_MODE", "sneaky_write")
    violated = protocol.execute_task(to_platform="codex", behavior_name="review", cwd=repo, task_text="audit")
    assert any("Read-only task modified" in v for v in violated.violations)


def test_skill_contract_and_repo_hygiene() -> None:
    skill_md = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
    parts = skill_md.split("---", 2)
    assert len(parts) == 3
    assert "name: agent-bridge" in parts[1]
    assert "不触发" in parts[1]
    assert len(skill_md.splitlines()) < 200

    local_path_re = re.compile(r"/Users/[A-Za-z0-9._-]+/")
    this_file = Path(__file__).resolve()
    ignored_dirs = {".git", "__pycache__", ".venv", ".pytest_cache", ".ruff_cache"}
    for path in REPO_ROOT.rglob("*"):
        if ignored_dirs.intersection(path.parts) or not path.is_file() or path.resolve() == this_file:
            continue
        if path.suffix in {".py", ".md", ".toml"}:
            text = path.read_text(encoding="utf-8")
            assert not local_path_re.search(text), f"Leaked local macOS user path in {path.relative_to(REPO_ROOT)}"
    assert json.loads(json.dumps({"state_dir": str(envs.state_dir())}))


def test_line_anchored_approval_and_status_propagation(
    isolated_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _ = isolated_env

    # Inline backticked [NEEDS_APPROVAL] in prose must not trigger approval
    monkeypatch.setenv("FAKE_CODEX_MODE", "prose_approval")
    prose_out = protocol.execute_task(to_platform="codex", behavior_name="review", cwd=repo, task_text="check prose")
    assert prose_out.needs_approval == ""
    assert "=== AGENT-BRIDGE RECEIPT [OK] ===" in protocol.format_receipt(prose_out)

    # Line-anchored [NEEDS_APPROVAL] triggers, and max-round/ephemeral run advises fresh `run` instead of `resume`
    monkeypatch.setenv("FAKE_CODEX_MODE", "needs_approval")
    ephemeral_app = protocol.execute_task(
        to_platform="codex", behavior_name="batch-run", cwd=repo, task_text="run batch"
    )
    assert "pip install scipy" in ephemeral_app.needs_approval
    ephemeral_receipt = protocol.format_receipt(ephemeral_app)
    assert "=== AGENT-BRIDGE RECEIPT [NEEDS_APPROVAL] ===" in ephemeral_receipt
    assert "fresh `run`" in ephemeral_receipt
    assert "resume this session" not in ephemeral_receipt

    # [STATUS] FAILED and multiline [STATUS]\nFAILED return MODEL_FAILED receipt and CLI exit code 2
    monkeypatch.setenv("FAKE_CODEX_MODE", "status_failed")
    exit_code = cli.main(["run", "--to", "codex", "--behavior", "review", "--cwd", str(repo), "--task", "check fail"])
    assert exit_code == 2
    assert "=== AGENT-BRIDGE RECEIPT [MODEL_FAILED] ===" in capsys.readouterr().out

    monkeypatch.setenv("FAKE_CODEX_MODE", "status_multiline_failed")
    exit_code = cli.main(
        ["run", "--to", "codex", "--behavior", "review", "--cwd", str(repo), "--task", "check multiline fail"]
    )
    assert exit_code == 2
    assert "=== AGENT-BRIDGE RECEIPT [MODEL_FAILED] ===" in capsys.readouterr().out

    # [STATUS] PARTIAL returns PARTIAL receipt and CLI exit code 2
    monkeypatch.setenv("FAKE_CODEX_MODE", "status_partial")
    exit_code = cli.main(
        ["run", "--to", "codex", "--behavior", "review", "--cwd", str(repo), "--task", "check partial"]
    )
    assert exit_code == 2
    assert "=== AGENT-BRIDGE RECEIPT [PARTIAL] ===" in capsys.readouterr().out


def test_batch_run_rejects_explicit_effort_override() -> None:
    b6 = get_behavior("batch-run")
    assert resolve_effort(b6, explicit_effort="low") == "low"
    with pytest.raises(BridgeError, match="locks effort"):
        resolve_effort(b6, explicit_effort="high")


def test_resume_locks_behavior_and_access_and_state_guards(
    isolated_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = isolated_env
    r1 = protocol.execute_task(to_platform="codex", behavior_name="review", cwd=repo, task_text="round 1")
    assert r1.session_id

    # Tracked read session cannot be widened to write or switched to another behavior
    with pytest.raises(BridgeError, match="tracked with behavior"):
        protocol.execute_task(
            to_platform="codex",
            behavior_name="core-implement",
            cwd=repo,
            task_text="widen behavior",
            resume_session_id=r1.session_id,
        )
    with pytest.raises(BridgeError, match="tracked with access"):
        protocol.execute_task(
            to_platform="codex",
            behavior_name="",
            cwd=repo,
            task_text="widen access",
            access_override="write",
            resume_session_id=r1.session_id,
        )

    # Concurrent write/read overlap on same lock root is rejected
    slot_w, _ = state.acquire_slot("codex", "core-implement", repo, access="write")
    with pytest.raises(BridgeError, match="already has an active bridge slot"):
        state.acquire_slot("codex", "routine-implement", repo, access="write")
    with pytest.raises(BridgeError, match="already has an active bridge slot"):
        state.acquire_slot("codex", "review", repo, access="read")
    state.release_slot_failure(slot_w, adapter="codex", reason="done", record_cooldown=False)

    # Concurrent resume on the same session is rejected even for read-only behaviors
    slot_r, _ = state.acquire_slot(
        "codex", "review", repo, access="read", resume_session_id=r1.session_id, max_rounds=2
    )
    with pytest.raises(BridgeError, match="already active in another bridge process"):
        state.acquire_slot("codex", "review", repo, access="read", resume_session_id=r1.session_id, max_rounds=2)
    state.release_slot_failure(slot_r, adapter="codex", reason="done", record_cooldown=False)

    # Active read blocks incoming write on the same repo lock root (even from a subdirectory), while read+read succeeds
    sub = repo / "pkg"
    sub.mkdir()
    read_slot, _ = state.acquire_slot("codex", "review", worktree.workspace_lock_root(repo), access="read")
    read_slot_2, _ = state.acquire_slot("codex", "blind-plan", worktree.workspace_lock_root(sub), access="read")
    with pytest.raises(BridgeError, match="already has an active bridge slot"):
        state.acquire_slot("codex", "core-implement", worktree.workspace_lock_root(sub), access="write")
    state.release_slot_failure(read_slot_2, adapter="codex", reason="done", record_cooldown=False)
    state.release_slot_failure(read_slot, adapter="codex", reason="done", record_cooldown=False)

    # Atomic max_rounds check inside acquire_slot
    with pytest.raises(BridgeError, match="allows at most 1 round"):
        state.acquire_slot("codex", "review", repo, resume_session_id=r1.session_id, max_rounds=1)

    # Older in-flight success must not erase a newer failure's cooldown
    older_slot, _ = state.acquire_slot("codex", "review", repo, access="read")
    newer_slot, _ = state.acquire_slot("codex", "review", repo, access="read")
    state.release_slot_failure(newer_slot, adapter="codex", reason="newer failure", record_cooldown=True)
    state.release_slot_success(
        older_slot,
        adapter="codex",
        session_id="",
        behavior="review",
        access="read",
        cwd=repo,
        model="gpt-6.3-astra",
        effort="high",
        round_no=1,
    )
    with pytest.raises(BridgeError, match="Cooldown active"):
        state.acquire_slot("codex", "review", repo, access="read")

    # Corrupt state.json raises BridgeError instead of silently wiping state
    state_file = envs.state_dir() / "state.json"
    state_file.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(BridgeError, match="Failed to read bridge state file"):
        state.read_status_summary()


def test_nonzero_codex_exit_fails_even_with_jsonl_message_and_scratch_isolated(
    isolated_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = isolated_env
    monkeypatch.setenv("FAKE_CODEX_MODE", "fail_with_partial_jsonl")
    with pytest.raises(BridgeError, match="exited with code 1"):
        protocol.execute_task(to_platform="codex", behavior_name="review", cwd=repo, task_text="crash mid-run")

    monkeypatch.setenv("FAKE_CODEX_MODE", "ok")
    out = protocol.execute_task(
        to_platform="codex",
        behavior_name="core-implement",
        cwd=repo,
        task_text="write with isolated scratch",
        force_cooldown=True,
    )
    assert "--add-dir" in out.answer
    scratch_dir = envs.workspace_scratch_dir(repo)
    assert str(scratch_dir) in out.answer
    assert scratch_dir.is_dir()


def test_subdirectory_snapshot_branch_switch_and_worktree_safety(isolated_env: tuple[Path, Path]) -> None:
    repo, _ = isolated_env
    sub = repo / "pkg"
    sub.mkdir()
    target = sub / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "pkg/mod.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add sub"], cwd=repo, check=True)

    snap_before = worktree.take_snapshot(sub)
    target.write_text("x = 2\n", encoding="utf-8")
    snap_after_edit = worktree.take_snapshot(sub)
    issues_edit = worktree.snapshot_violations(snap_before, snap_after_edit)
    assert any("pkg/mod.py" in issue for issue in issues_edit)

    subprocess.run(["git", "checkout", "--", "pkg/mod.py"], cwd=repo, check=True)
    subprocess.run(["git", "checkout", "-q", "-b", "same-sha-branch"], cwd=repo, check=True)
    snap_after_branch = worktree.take_snapshot(sub)
    assert snap_before.head == snap_after_branch.head
    issues_branch = worktree.snapshot_violations(snap_before, snap_after_branch)
    assert any("branch" in issue for issue in issues_branch)

    # Worktree removal with force=True must preserve unmerged commits on bridge/ branch
    wt_path, wt_branch = worktree.create_isolated_worktree(repo, "keep-commits")
    (wt_path / "committed.txt").write_text("important\n", encoding="utf-8")
    subprocess.run(["git", "add", "committed.txt"], cwd=wt_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "unmerged work"], cwd=wt_path, check=True)
    worktree.remove_isolated_worktree(wt_path, force=True)
    assert not wt_path.exists()
    branch_check = subprocess.run(["git", "rev-parse", "--verify", wt_branch], cwd=repo, capture_output=True, text=True)
    assert branch_check.returncode == 0

    with pytest.raises(BridgeError, match="Failed to compute diff"):
        worktree.collect_review_diff(repo, diff_base="nonexistent-ref")


def test_install_target_refuses_self_overwrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location("agent_bridge_install", REPO_ROOT / "scripts" / "install.py")
    assert spec and spec.loader
    install_script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(install_script)

    fake_repo = tmp_path / "agent-bridge"
    fake_repo.mkdir()
    marker = fake_repo / "SKILL.md"
    marker.write_text("keep me", encoding="utf-8")
    monkeypatch.setattr(install_script, "REPO_ROOT", fake_repo)

    with pytest.raises(SystemExit, match="Refusing to overwrite REPO_ROOT"):
        install_script.install_target(tmp_path)
    assert marker.is_file()

    # Ancestor directory self-deletion must also be refused when REPO_ROOT is nested under dest
    nested_repo = fake_repo / "nested" / "sub"
    nested_repo.mkdir(parents=True)
    nested_marker = nested_repo / "SKILL.md"
    nested_marker.write_text("keep nested", encoding="utf-8")
    monkeypatch.setattr(install_script, "REPO_ROOT", nested_repo)

    with pytest.raises(SystemExit, match="Refusing to overwrite REPO_ROOT"):
        install_script.install_target(tmp_path)
    assert nested_marker.is_file()


def test_default_worktree_root_and_prestart_worktree_cleanup(
    isolated_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = isolated_env
    wt_dir = envs.worktree_root()
    monkeypatch.delenv("AGENT_BRIDGE_WORKTREE_DIR", raising=False)
    assert envs.worktree_root() == Path.home() / ".cache" / "agent-bridge" / "worktrees"
    monkeypatch.setenv("AGENT_BRIDGE_WORKTREE_DIR", str(wt_dir))

    # Missing CODEX_BIN causes pre-start failure in adapter.invoke and must clean up newly created worktree
    monkeypatch.setenv("CODEX_BIN", str(repo / "nonexistent_codex_bin"))
    with pytest.raises(BridgeError, match="not executable"):
        protocol.execute_task(
            to_platform="codex",
            behavior_name="core-implement",
            cwd=repo,
            task_text="prestart fail",
            new_worktree_slug="cleanup-me",
        )
    assert not list(wt_dir.glob("*cleanup-me*"))


def test_codex_resolve_binary_nvm_fallback_and_node_path_prepend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_path = tmp_path / "empty_path"
    empty_path.mkdir()
    nvm_root = tmp_path / "nvm"

    for ver in ("v9.10.0", "v10.2.0", "v22.0.0-rc.2"):
        ver_bin = nvm_root / "versions" / "node" / ver / "bin"
        ver_bin.mkdir(parents=True)
        ver_codex = ver_bin / "codex"
        ver_codex.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        ver_codex.chmod(ver_codex.stat().st_mode | stat.S_IEXEC)

    rc10_dir = nvm_root / "versions" / "node" / "v22.0.0-rc.10"
    rc10_bin = rc10_dir / "bin"
    rc10_bin.mkdir(parents=True)
    target_js = rc10_dir / "lib" / "node_modules" / "codex" / "bin" / "codex.js"
    target_js.parent.mkdir(parents=True)
    target_js.write_text(
        '#!/usr/bin/env fake_node_rt\nif [ "$1" = "login" ] && [ "$2" = "status" ]; then\n  echo "Logged in using ChatGPT"\n  exit 0\nfi\nexit 1\n',
        encoding="utf-8",
    )
    target_js.chmod(target_js.stat().st_mode | stat.S_IEXEC)

    fake_rt = rc10_bin / "fake_node_rt"
    fake_rt.write_text('#!/bin/sh\nexec /bin/sh "$@"\n', encoding="utf-8")
    fake_rt.chmod(fake_rt.stat().st_mode | stat.S_IEXEC)

    rc10_codex = rc10_bin / "codex"
    rc10_codex.symlink_to("../lib/node_modules/codex/bin/codex.js")

    monkeypatch.setattr(codex_mod, "CHATGPT_APP_CODEX", str(tmp_path / "no-chatgpt-app"))
    monkeypatch.setenv("CODEX_BIN", "")
    monkeypatch.delenv("NVM_BIN", raising=False)
    monkeypatch.setenv("PATH", str(empty_path))
    monkeypatch.setenv("NVM_DIR", str(nvm_root))

    assert codex_mod._nvm_version_key("v22.0.0") > codex_mod._nvm_version_key("v22.0.0-rc.10")
    assert codex_mod._nvm_version_key("v22.0.0-rc.10") > codex_mod._nvm_version_key("v22.0.0-rc.2")
    assert codex_mod._nvm_version_key("v10.2.0") > codex_mod._nvm_version_key("v9.10.0")

    adapter = CodexAdapter()
    resolved = adapter.resolve_binary()
    assert resolved == str(rc10_codex.absolute())

    healthy, detail = adapter.check_health()
    assert healthy is True
    assert "Logged in using ChatGPT" in detail

    # PATH unset falls back to os.defpath, and prepend dir containing pathsep is skipped
    monkeypatch.delenv("PATH", raising=False)
    fallback_env = envs.sanitized_child_env(prepend_path_dir=rc10_bin)
    assert fallback_env["PATH"].startswith(f"{rc10_bin}{os.pathsep}")
    assert os.defpath in fallback_env["PATH"]
    colon_dir = Path(f"/tmp/bad{os.pathsep}dir")
    skipped_env = envs.sanitized_child_env(prepend_path_dir=colon_dir)
    assert "PATH" not in skipped_env

    # Invalid ~missing_user in NVM_BIN / NVM_DIR must not crash
    monkeypatch.setenv("NVM_BIN", "~missing_codex_user/bin")
    monkeypatch.setenv("NVM_DIR", "~missing_codex_user/.nvm")
    assert envs.nvm_bin_override() is None
    assert envs.nvm_dir() != Path.home() / ".nvm"
