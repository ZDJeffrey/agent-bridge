from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from agent_bridge import envs
from agent_bridge.errors import BridgeError

SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


@dataclass(frozen=True)
class WorkspaceSnapshot:
    head: str
    status_entries: dict[str, tuple[str, tuple[int, int] | None]]


@dataclass(frozen=True)
class DiffSummary:
    changed_files: int
    changed_lines: int
    shortstat: str


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(cwd), "-c", "core.quotePath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def repo_root(cwd: Path) -> Path:
    proc = _git(cwd, "rev-parse", "--show-toplevel")
    if proc.returncode != 0 or not proc.stdout.strip():
        raise BridgeError(f"{cwd} is not inside a Git repository: {proc.stderr.strip()}", 1)
    return Path(proc.stdout.strip()).resolve()


def create_isolated_worktree(repo_dir: Path, slug: str, base_ref: str = "HEAD") -> tuple[Path, str]:
    """Create a clean isolated git worktree and dedicated branch under the system temp worktree root."""
    root = repo_root(repo_dir)
    clean_slug = SLUG_RE.sub("-", slug.strip()).strip("-") or "task"
    stamp = f"{int(time.time()) % 100000:05d}"
    branch = f"bridge/{clean_slug}-{stamp}"
    wt_base = envs.worktree_root()
    wt_base.mkdir(parents=True, exist_ok=True)
    wt_path = (wt_base / f"{root.name}-{clean_slug}-{stamp}").resolve()

    proc = _git(root, "worktree", "add", "-b", branch, str(wt_path), base_ref)
    if proc.returncode != 0:
        raise BridgeError(f"Failed to create git worktree at {wt_path}: {proc.stderr.strip()}", 1)
    return wt_path, branch


def remove_isolated_worktree(wt_path: Path, *, force: bool = False) -> None:
    """Remove an isolated git worktree after verifying it holds no uncommitted changes."""
    target = wt_path.resolve()
    if not target.is_dir():
        raise BridgeError(f"Worktree directory does not exist: {target}", 1)

    status = _git(target, "status", "--porcelain", "-uall")
    if status.returncode != 0:
        raise BridgeError(f"Cannot inspect git status of {target}: {status.stderr.strip()}", 1)
    if status.stdout.strip() and not force:
        raise BridgeError(
            f"Worktree {target} has uncommitted changes; merge/commit or pass --force to discard.",
            1,
        )

    common = _git(target, "rev-parse", "--git-common-dir")
    branch_proc = _git(target, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""

    main_git_dir = Path(common.stdout.strip()).resolve() if common.returncode == 0 and common.stdout.strip() else target
    rm_args = ["worktree", "remove", *(["--force"] if force else []), str(target)]
    rm_proc = subprocess.run(
        ["git", f"--git-dir={main_git_dir}", *rm_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if rm_proc.returncode != 0:
        raise BridgeError(f"Failed to remove worktree {target}: {rm_proc.stderr.strip()}", 1)

    if branch.startswith("bridge/") and force:
        subprocess.run(
            ["git", f"--git-dir={main_git_dir}", "branch", "-D", branch],
            capture_output=True,
            text=True,
        )


def ensure_clean_write_target(cwd: Path, *, allow_dirty: bool) -> None:
    if allow_dirty:
        return
    status = _git(cwd, "status", "--porcelain", "-uall")
    if status.returncode == 0 and status.stdout.strip():
        dirty_count = len([line for line in status.stdout.splitlines() if line.strip()])
        raise BridgeError(
            f"Target workspace {cwd} has {dirty_count} uncommitted file(s). "
            "Pass `--new-worktree <slug>` to isolate execution in a clean git worktree, or `--allow-dirty` if already inside a dedicated worktree.",
            1,
        )


def take_snapshot(cwd: Path) -> WorkspaceSnapshot:
    def file_stat(rel: str) -> tuple[int, int] | None:
        try:
            st = (cwd / rel).stat()
            return st.st_size, st.st_mtime_ns
        except OSError:
            return None

    status = _git(cwd, "status", "--porcelain", "-uall", "-z")
    if status.returncode == 0:
        head = _git(cwd, "rev-parse", "HEAD").stdout.strip()
        entries: dict[str, tuple[str, tuple[int, int] | None]] = {}
        parts = status.stdout.split("\0")
        idx = 0
        while idx < len(parts):
            item = parts[idx]
            idx += 1
            if len(item) <= 3:
                continue
            code, rel = item[:2], item[3:]
            entries[rel] = (code, file_stat(rel))
            if ("R" in code or "C" in code) and idx < len(parts):
                old_rel = parts[idx]
                idx += 1
                if old_rel:
                    entries[old_rel] = (code + "<-", file_stat(old_rel))
        return WorkspaceSnapshot(head=head, status_entries=entries)

    fallback: dict[str, tuple[str, tuple[int, int] | None]] = {}
    for path in cwd.rglob("*"):
        if ".git" in path.parts or not path.is_file():
            continue
        rel = str(path.relative_to(cwd))
        fallback[rel] = ("", file_stat(rel))
    return WorkspaceSnapshot(head="", status_entries=fallback)


def snapshot_violations(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> list[str]:
    issues: list[str] = []
    if before.head != after.head:
        issues.append(
            f"HEAD changed from {before.head[:8]} to {after.head[:8]} (unexpected git commit or branch switch)"
        )
    touched = sorted(
        key
        for key in (set(before.status_entries) | set(after.status_entries))
        if before.status_entries.get(key) != after.status_entries.get(key)
    )
    if touched:
        sample = ", ".join(touched[:15])
        issues.append(f"Read-only task modified {len(touched)} file(s): {sample}")
    return issues


def collect_review_diff(cwd: Path, diff_base: str | None = None, max_bytes: int = 60000) -> str:
    spec = ["diff", "HEAD"] if not diff_base or diff_base == "HEAD" else ["diff", f"{diff_base}...HEAD"]
    proc = _git(cwd, *spec)
    if proc.returncode != 0:
        return ""
    chunks = [proc.stdout.rstrip()] if proc.stdout.strip() else []
    if not diff_base or diff_base == "HEAD":
        untracked = _git(cwd, "ls-files", "--others", "--exclude-standard", "-z")
        if untracked.returncode == 0 and untracked.stdout:
            for rel in [p for p in untracked.stdout.split("\0") if p][:30]:
                u_diff = _git(cwd, "diff", "--no-index", "--", "/dev/null", rel)
                if u_diff.stdout.strip():
                    chunks.append(u_diff.stdout.rstrip())
    combined = "\n".join(chunks).strip()
    if not combined:
        return ""
    encoded = combined.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return f"\n\nAttached Workspace Diff (`git {' '.join(spec)}`):\n```diff\n{combined}\n```"
    diff_file = envs.log_dir() / f"review-diff-{int(time.time() * 1000)}.patch"
    diff_file.parent.mkdir(parents=True, exist_ok=True)
    diff_file.write_text(combined, encoding="utf-8")
    return f"\n\nAttached Workspace Diff is large ({len(encoded)} bytes); read directly from: {diff_file}"


def summarize_diff(cwd: Path) -> DiffSummary:
    numstat = _git(cwd, "diff", "HEAD", "--numstat")
    if numstat.returncode != 0:
        return DiffSummary(changed_files=0, changed_lines=0, shortstat="")
    files = 0
    lines = 0
    for row in numstat.stdout.splitlines():
        parts = row.split("\t")
        if len(parts) >= 3:
            files += 1
            added = int(parts[0]) if parts[0].isdigit() else 0
            deleted = int(parts[1]) if parts[1].isdigit() else 0
            lines += added + deleted
    untracked = _git(cwd, "ls-files", "--others", "--exclude-standard", "-z")
    if untracked.returncode == 0 and untracked.stdout:
        for rel in [p for p in untracked.stdout.split("\0") if p]:
            files += 1
            try:
                lines += sum(1 for _ in (cwd / rel).open("rb"))
            except OSError:
                pass
    short = _git(cwd, "diff", "HEAD", "--shortstat").stdout.strip()
    return DiffSummary(changed_files=files, changed_lines=lines, shortstat=short)
