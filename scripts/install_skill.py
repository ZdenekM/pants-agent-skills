#!/usr/bin/env python3
"""Install the Pants skill bundle into an agent runtime skill directory.

With --check, compare an installed copy against the source instead and exit 1
when they differ, so a stale install is found before an agent reads it.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import filecmp
import fnmatch
import os
from pathlib import Path
import shutil
import stat
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SKILL_DIR = REPO_ROOT / "skills" / "pants"
IGNORED_PATTERNS = ("__pycache__", "*.pyc", ".pytest_cache")
RUNTIMES = ("generic", "codex", "claude")
CHECK_STALE = 1
CHECK_ERROR = 2


def backup_path_for(target: Path, timestamp: str) -> Path:
    """Where --backup moves an existing install.

    Outside the skills root on purpose: a runtime loads every directory with a
    SKILL.md under its root, so a backup next to the install is a second,
    stale copy of the same skill that the agent may pick instead.
    """
    # absolute(), not resolve(): a symlinked skills root keeps its backups beside the link.
    root = Path(os.path.normpath(target.parent.absolute()))
    if root.parent == root:
        raise SystemExit(f"Cannot place backups beside the filesystem root: {root}")
    backups = root.with_name(f"{root.name}-backups")
    # The lexical answer can differ from the physical one (`..` after a symlink).
    real_root = os.path.realpath(target.parent)
    real_backups = os.path.realpath(backups)
    if os.path.dirname(real_root) == real_root:
        raise SystemExit(f"Cannot place backups beside the filesystem root: {target.parent}")
    if real_backups == real_root or real_backups.startswith(real_root.rstrip(os.sep) + os.sep):
        raise SystemExit(f"Backups for {target} would land inside the skills root {real_root}")
    candidate = backups / f"{target.name}.backup.{timestamp}"
    counter = 1
    while candidate.exists():
        candidate = backups / f"{target.name}.backup.{timestamp}.{counter}"
        counter += 1
    return candidate


def target_root_for_runtime(runtime: str) -> Path:
    if runtime == "claude":
        claude_home = os.environ.get("CLAUDE_CONFIG_DIR")
        return (Path(claude_home).expanduser() if claude_home else Path.home() / ".claude") / "skills"
    if runtime == "codex":
        codex_home = os.environ.get("CODEX_HOME")  # empty counts as unset, as in Codex
        return (Path(codex_home).expanduser() if codex_home else Path.home() / ".codex") / "skills"
    if runtime != "generic":
        raise SystemExit(f"Unknown runtime profile: {runtime}")

    configured = os.environ.get("AGENT_SKILLS_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".agents" / "skills"


def copy_skill(source: Path, target: Path, dry_run: bool, force: bool, backup: bool) -> None:
    if not source.is_dir():
        raise SystemExit(f"Skill source does not exist: {source}")

    if target.exists():
        if backup:
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_path = backup_path_for(target, timestamp)
            print(f"Backup existing skill: {target} -> {backup_path}")
            if not dry_run:
                backup_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(target), str(backup_path))
        elif force:
            print(f"Replace existing skill: {target}")
            if not dry_run:
                shutil.rmtree(target)
        else:
            raise SystemExit(
                f"Target already exists: {target}\n"
                "Use --backup to preserve it or --force to replace it."
            )

    print(f"Install skill: {source} -> {target}")
    if dry_run:
        return

    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        source,
        target,
        ignore=shutil.ignore_patterns(*IGNORED_PATTERNS),
    )


def _ignored(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pattern) for pattern in IGNORED_PATTERNS)


def _bundle_files(root: Path) -> set[str]:
    """Relative paths of the files in a skill copy, following symlinks.

    An install may be a tree of symlinks (a dotfiles manager linking file by
    file, or whole directories); what the agent reads is the content behind
    them. A link back to a directory on the current path is a loop and is not
    followed; two links to the same sibling directory are both listed. Errors
    propagate as OSError so the caller reports a failed check, never a pass.
    """
    files: set[str] = set()

    def walk(directory: Path, relative: Path, ancestors: frozenset[str]) -> None:
        with os.scandir(directory) as entries:
            children = sorted(entries, key=lambda entry: entry.name)
        for entry in children:
            if _ignored(entry.name):
                continue
            path = Path(entry.path)
            if entry.is_dir(follow_symlinks=True):
                real = os.path.realpath(path)
                if real not in ancestors:
                    walk(path, relative / entry.name, ancestors | {real})
            else:
                files.add((relative / entry.name).as_posix())

    walk(root, Path(), frozenset({os.path.realpath(root)}))
    return files


def compare_skill(source: Path, target: Path) -> list[str]:
    """Differences between the source bundle and an installed copy."""
    # Not Path.glob() or Path.is_dir(): they hide permission errors, and the
    # check must then fail rather than pass.
    try:
        with os.scandir(target.parent) as entries:
            names = sorted(entry.name for entry in entries)
    except (FileNotFoundError, NotADirectoryError):
        names = []
    problems = [
        f"duplicate copy the runtime also loads: {target.parent / name}"
        for name in names
        if fnmatch.fnmatchcase(name, f"{target.name}.backup.*") and os.path.lexists(target.parent / name / "SKILL.md")
    ]
    try:
        installed = stat.S_ISDIR(os.stat(target).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        installed = False
    if not installed:
        return [f"not installed: {target}", *problems]
    source_files = _bundle_files(source)
    target_files = _bundle_files(target)
    problems += [f"missing: {name}" for name in sorted(source_files - target_files)]
    problems += [f"extra: {name}" for name in sorted(target_files - source_files)]
    for name in sorted(source_files & target_files):
        try:
            same = filecmp.cmp(source / name, target / name, shallow=False)
        except FileNotFoundError:
            # A dangling link in the install is drift; any other error means
            # the comparison itself failed and propagates.
            problems.append(f"unreadable: {name} (broken link)")
            continue
        if not same:
            problems.append(f"differs: {name}")
    return problems


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Install the Pants Agent Skill.")
    parser.add_argument("--skill-dir", type=Path, default=DEFAULT_SKILL_DIR, help="Source skill directory.")
    parser.add_argument("--target-root", type=Path, help="Directory that contains installed skills.")
    parser.add_argument(
        "--runtime",
        choices=RUNTIMES,
        default="generic",
        help=(
            "Runtime install profile. generic uses $AGENT_SKILLS_DIR or "
            "$HOME/.agents/skills; codex uses ${CODEX_HOME:-$HOME/.codex}/skills; "
            "claude uses ${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills."
        ),
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Compare the installed skill with the source: exit 0 when equal, 1 when stale, 2 on error. Changes nothing.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print actions without copying files.")
    parser.add_argument("--force", action="store_true", help="Replace an existing installed skill.")
    parser.add_argument("--backup", action="store_true", help="Rename an existing installed skill before copying.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.check and (args.force or args.backup or args.dry_run):
        print("--check changes nothing; do not combine it with --force, --backup, or --dry-run.", file=sys.stderr)
        return CHECK_ERROR
    if args.force and args.backup:
        raise SystemExit("Use either --force or --backup, not both.")

    target_root = args.target_root.expanduser() if args.target_root else target_root_for_runtime(args.runtime)
    source = args.skill_dir.expanduser().resolve()
    target = target_root.expanduser() / source.name
    if args.check:
        if not source.is_dir():
            print(f"Skill source does not exist: {source}", file=sys.stderr)
            return CHECK_ERROR
        try:
            problems = compare_skill(source, target)
        except OSError as exc:
            print(f"Could not compare {source} with {target}: {exc}", file=sys.stderr)
            return CHECK_ERROR
        for problem in problems:
            print(problem)
        print(f"{'Stale' if problems else 'Up to date'}: {target} (source {source})")
        return CHECK_STALE if problems else 0
    copy_skill(source, target, args.dry_run, args.force, args.backup)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
