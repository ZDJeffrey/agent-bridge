from __future__ import annotations

import json
import re
import stat
import subprocess
from pathlib import Path

import pytest

from agent_bridge import envs, protocol, state, worktree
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
    assert outcome.model == "gpt-6.2-astra"

    # Concurrency limit check + dead PID pruning
    monkeypatch.setenv("AGENT_BRIDGE_MAX_CONCURRENCY", "1")
    slot = state.acquire_slot("codex", "review", repo)
    with pytest.raises(BridgeError, match="Concurrency limit reached"):
        state.acquire_slot("codex", "review", repo)
    state.release_slot_failure(slot, adapter="codex", reason="done", record_cooldown=False)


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
    assert outcome.model == "gpt-6.2-sol"
    assert outcome.changed_lines >= 135
    receipt = protocol.format_receipt(outcome)
    assert "B5 DIFF SANITIZE & VERIFY" in receipt

    # Removing dirty worktree without --force must refuse to prevent data loss
    with pytest.raises(BridgeError, match="uncommitted changes"):
        worktree.remove_isolated_worktree(outcome.cwd, force=False)
    worktree.remove_isolated_worktree(outcome.cwd, force=True)
    assert not outcome.cwd.exists()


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
