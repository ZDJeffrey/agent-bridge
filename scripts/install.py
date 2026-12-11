#!/usr/bin/env python3
"""Install agent-bridge as a symlinked skill into local agent skill directories."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_NAME = "agent-bridge"


def install_target(base_skills_dir: Path, *, copy_mode: bool = False) -> Path:
    base_skills_dir.mkdir(parents=True, exist_ok=True)
    dest = base_skills_dir / SKILL_NAME
    if dest.exists() and not dest.is_symlink() and REPO_ROOT.resolve().is_relative_to(dest.resolve()):
        raise SystemExit("Refusing to overwrite REPO_ROOT or its ancestor directory")
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
    elif dest.is_dir():
        shutil.rmtree(dest)

    if copy_mode:
        shutil.copytree(
            REPO_ROOT,
            dest,
            ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".ruff_cache", ".venv"),
        )
    else:
        dest.symlink_to(REPO_ROOT, target_is_directory=True)
    return dest


def main() -> int:
    parser = argparse.ArgumentParser(description="Install agent-bridge skill symlink")
    parser.add_argument(
        "--gemini-skills",
        default="~/.gemini/config/skills",
        help="Antigravity / Gemini skills directory (default: ~/.gemini/config/skills)",
    )
    parser.add_argument("--codex-skills", help="Optional Codex skills directory (e.g., ~/.codex/skills)")
    parser.add_argument("--claude-skills", help="Optional Claude skills directory (e.g., ~/.claude/skills)")
    parser.add_argument("--copy", action="store_true", help="Copy files instead of creating a symlink")
    args = parser.parse_args()

    targets = [Path(args.gemini_skills).expanduser()]
    if args.codex_skills:
        targets.append(Path(args.codex_skills).expanduser())
    if args.claude_skills:
        targets.append(Path(args.claude_skills).expanduser())

    for base in targets:
        installed = install_target(base, copy_mode=args.copy)
        print(f"Installed {SKILL_NAME} -> {installed} ({'copy' if args.copy else 'symlink'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
