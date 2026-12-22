#!/usr/bin/env python3
"""Report and optionally trim Pants cache directories.

The default mode is read-only. Deletion only happens with --apply and an
explicit --limit for the cache category that is over the limit.

Cache locations are resolved the way Pants resolves them: `pants.toml`, then
any `pantsrc_files` that exist, then `PANTS_*` environment variables. A repo's
`pants.toml` is therefore not authoritative on its own -- a machine-level rc
file can redirect the cache elsewhere and leave the directory named in
`pants.toml` behind as dead weight. Those shadowed directories are reported
separately so they are not mistaken for the live cache.

Each pex root is also checked for two hazards no size limit catches: resolve
staging directories that a run ending abruptly mid-resolve leaves behind, and cache layout shards
that a given `pex3` cannot see (its `cache prune` then deletes bootstraps that
live entries still use). The layout check runs `pex3` only when `--pex3` names
one; its `cache info` is pointed at an empty temporary root, though the command
itself may download pex (e.g. through uvx).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any

from pants_repo_probe import _list_option, find_buildroot, load_toml


CACHE_NAMES = ("launcher", "named_caches", "local_store")
BYTES_PER_MB = 1024 * 1024

ENV_PLACEHOLDER = re.compile(r"%\(env\.([A-Za-z_][A-Za-z0-9_]*)\)s")

# Environment overrides take precedence over every config file.
ENV_OVERRIDES = {
    "named_caches": "PANTS_NAMED_CACHES_DIR",
    "local_store": "PANTS_LOCAL_STORE_DIR",
}

CONFIG_KEYS = {
    "named_caches": "named_caches_dir",
    "local_store": "local_store_dir",
}

# Pex roots are version-sharded: `unzipped_pexes/<v>` and `venvs/<v>` hold the
# root entries, while the bootstraps and user code they point at live in
# unversioned directories. `pex3 cache prune` only enumerates the shards of its
# own version, so any other populated shard makes its "unused" verdict wrong.
PEX_ROOT_ENTRY_KINDS = ("unzipped_pexes", "venvs")

# A shard line of `pex3 cache info`, e.g. "Virtual Environments: venvs/3".
PEX3_SHARD_LINE = re.compile(r"^[A-Za-z][^:]*: ([a-z_]+)[\\/]([0-9]+)$")  # "\\" on Windows

PEX3_TIMEOUT_SECONDS = 120
STAGING_PATHS_REPORTED = 20


def platform_cache_dir(home: Path) -> Path:
    """The OS cache directory, resolved the way Pants' engine resolves it.

    Pants has no Python-side reference to XDG_CACHE_HOME, but its native engine
    honors it on Linux -- verified against a live Pants: with XDG_CACHE_HOME
    set, `help-advanced global` reports the defaults under that directory.
    """
    if sys.platform == "darwin":
        return home / "Library" / "Caches"
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        return Path(local_app_data) if local_app_data else home / "AppData" / "Local"
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg and xdg.strip() and os.path.isabs(xdg):
        return Path(xdg)
    return home / ".cache"


def default_launcher_cache(home: Path) -> Path:
    # The scie launcher stores its bootstraps under SCIE_BASE when set.
    scie_base = os.environ.get("SCIE_BASE")
    if scie_base and scie_base.strip():
        return Path(scie_base)
    return platform_cache_dir(home) / "nce"


def user_pex_roots(home: Path) -> list[Path]:
    """PEX_ROOT locations pex uses outside any Pants-managed named cache.

    Current pex defaults to the platform cache dir; older versions used
    ``~/.pex``. Both can hold tens of gigabytes and neither is bounded by any
    Pants option, so both are reported.
    """
    primary = platform_cache_dir(home) / "pex"

    env_root = os.environ.get("PEX_ROOT")
    roots: list[Path] = []
    if env_root and env_root.strip():
        # PEX_ROOT is routinely exported as "~/.cache/pex"; without expansion
        # that is a relative path that never exists and the user's real pex
        # root drops out of the report entirely.
        roots.append(expand_pex_root(env_root, home))
    roots.extend([primary, home / ".pex"])

    seen: set[str] = set()
    unique: list[Path] = []
    for root in roots:
        key = _real(root)
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


def expand_tilde(value: str, home: Path) -> str:
    # Resolve "~" against the home passed in, not the process environment, so a
    # caller can point the whole resolution at a different home directory.
    # "~user" is deliberately NOT expanded: consulting the system password
    # database would escape that home.
    if value == "~" or value.startswith(("~/", "~" + os.sep)):
        return str(home / value[1:].lstrip("/" + os.sep))
    return value


def expand_pex_root(value: str, home: Path) -> Path:
    """Expand PEX_ROOT; pex itself expands "~" there, unlike Pants in its options."""
    return home / expand_tilde(os.path.expandvars(value), home)


def interpolate(value: Any, buildroot: Path, home: Path) -> Any:
    """Substitute the `%(...)s` placeholders Pants supports in config files.

    Config files only: Pants takes `PANTS_*` environment values literally. It
    expands neither "~" nor "$VAR" in either place.
    """
    if isinstance(value, dict):
        return {key: interpolate(item, buildroot, home) for key, item in value.items()}
    if isinstance(value, list):
        return [interpolate(item, buildroot, home) for item in value]
    if not isinstance(value, str):
        return value
    value = value.replace("%(homedir)s", str(home)).replace("%(buildroot)s", str(buildroot))
    # Pants rejects an unset variable. Keep the placeholder, so deletion is refused.
    return ENV_PLACEHOLDER.sub(lambda match: os.environ.get(match.group(1), match.group(0)), value)


def has_unresolved_interpolation(path: Path) -> bool:
    """True when a `%(...)s` placeholder survived expansion.

    Pants supports `[DEFAULT]` substitutions this helper does not implement.
    Treating such a value as a real directory would invent a path and, worse,
    make the genuinely live cache look abandoned.
    """
    return "%(" in str(path)


def _within(inner: str, outer: str) -> bool:
    return inner == outer or inner.startswith(outer.rstrip(os.sep) + os.sep)


def _real(path: Path) -> str:
    """Normalized identity of a path, for comparing two spellings of one dir.

    Home directories and build roots are commonly symlinks, so raw Path
    equality reports the live cache as a stale duplicate of itself.
    """
    return os.path.realpath(str(path))


def _global_scope(config: dict[str, Any]) -> dict[str, Any]:
    scope = config.get("GLOBAL", {})
    return scope if isinstance(scope, dict) else {}


def _parse_env_list(raw: str, current: list[str]) -> list[str]:
    """Parse a Pants list option supplied through the environment.

    A leading "+" is Pants' append syntax: it extends the existing value rather
    than replacing it. Reading it as a replacement drops rc files that redirect
    the cache, which would point deletion at the wrong directory.
    """
    text = raw.strip()
    append = text.startswith("+")
    if append:
        text = text[1:].strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    items = [item.strip().strip("'\"") for item in re.split(r"[,\n]+", text)]
    parsed = [item for item in items if item]
    return current + parsed if append else parsed


def _apply_list_ops(raw: Any, current: list[str]) -> list[str]:
    """Resolve a TOML list option that may use Pants' add/remove dict form."""
    if isinstance(raw, dict):
        result = list(current)
        result.extend(_list_option(raw))
        for item in _list_option(raw.get("remove")):
            while item in result:
                result.remove(item)
        return result
    return _list_option(raw)


def config_layers(
    buildroot: Path, home: Path, warnings: list[str]
) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
    """Config sources in Pants precedence order, lowest first.

    The second element is False when a config file could not be read or parsed.
    Resolution then silently falls back to defaults, so deletion must be
    refused rather than aimed at a directory we only guessed at.
    """
    config_problems: list[str] = []

    def read(path: Path) -> dict[str, Any]:
        local: list[str] = []
        parsed = load_toml(path, local)
        warnings.extend(local)
        config_problems.extend(local)
        # Pants rejects the whole file over one unset variable. Check here, before a
        # list edit or an override can hide the placeholder.
        text = json.dumps(parsed, default=str)
        unset = sorted({name for name in ENV_PLACEHOLDER.findall(text) if name not in os.environ})
        if unset:
            problem(f"{path} uses unset environment variables: {', '.join(unset)}. Pants rejects it.")
        scope = _global_scope(parsed)
        rc_text = json.dumps(interpolate(scope.get("pantsrc_files"), buildroot, home), default=str)
        if "%(" in ENV_PLACEHOLDER.sub("", rc_text):
            problem(f"{path} uses a placeholder this helper does not support in pantsrc_files.")
        return scope

    def problem(message: str) -> None:
        warnings.append(message)
        config_problems.append(message)

    default_config = buildroot / "pants.toml"
    env_config = os.environ.get("PANTS_CONFIG_FILES")
    if env_config is not None and env_config.strip():
        config_files = _parse_env_list(env_config, ["pants.toml"])
    else:
        config_files = ["pants.toml"]

    layers: list[tuple[str, dict[str, Any]]] = []
    base: dict[str, Any] = {}
    for raw_config in config_files:
        config_path = buildroot / raw_config
        if _exists(config_path) is False:
            problem(f"PANTS_CONFIG_FILES names {raw_config}, which does not exist (\"~\" is not expanded).")
            continue
        scope = read(config_path)
        layers.append((str(config_path), scope))
        base = {**base, **scope}
    if not layers:
        layers = [(str(default_config), {})]

    env_pantsrc = os.environ.get("PANTS_PANTSRC")
    if env_pantsrc is not None and env_pantsrc.strip():
        enabled = env_pantsrc.strip().lower() not in ("false", "0", "no", "off")
    else:
        enabled = base.get("pantsrc", True) is not False
    if not enabled:
        return layers, not config_problems

    env_files = os.environ.get("PANTS_PANTSRC_FILES")

    def existing_rc_files(home_rc: str, expand: bool) -> list[Path]:
        files = ["/etc/pantsrc", home_rc, ".pants.rc"]  # the default; later files win
        if "pantsrc_files" in base:
            # An explicit empty list disables rc files; `.add`/`.remove` adjust the
            # defaults rather than replacing them.
            files = _apply_list_ops(interpolate(base["pantsrc_files"], buildroot, home), files)
        if env_files is not None and env_files.strip():
            files = _parse_env_list(env_files, files)
        paths = [buildroot / (expand_tilde(raw, home) if expand else raw) for raw in files]
        # Of a repeated file only the last position matters.
        return [
            path for index, path in enumerate(paths)
            if _exists(path) is not False and path not in paths[index + 1 :]
        ]

    # Since 2.25 Pants expands "~" in its built-in default before `.add`/`.remove`
    # apply, and never in a configured entry; older versions expanded the final list.
    rc_paths = existing_rc_files(str(home / ".pants.rc"), expand=False)
    if rc_paths != existing_rc_files("~/.pants.rc", expand=True):
        problem(
            "Which pantsrc_files apply depends on the Pants version: 2.25 and newer do not expand \"~\" "
            "in a configured entry, older ones do. This report assumes 2.25 or newer. List the files as "
            "%(homedir)s/... in pants.toml, or as absolute paths in the environment."
        )
    for rc_path in rc_paths:
        layers.append((str(rc_path), read(rc_path)))
    return layers, not config_problems


def resolve_cache_option(
    name: str,
    layers: list[tuple[str, dict[str, Any]]],
    default: Path,
    buildroot: Path,
    home: Path,
) -> tuple[Path, str, list[tuple[Path, str]]]:
    """Return (effective path, source label, every candidate location).

    Candidates include the built-in default and each configured value, in
    precedence order. Any candidate that is not the effective one is a place a
    cache may have been left behind -- including the built-in default, which a
    repo abandons the moment it sets the option for the first time.
    """
    candidates: list[tuple[Path, str]] = [(default, "default")]
    key = CONFIG_KEYS.get(name)
    if key is None:
        return default, "default", candidates

    effective = default
    source = "default"
    # pathlib leaves "~" and "$VAR" alone, and so does Pants: "~/x" is the
    # directory "<buildroot>/~/x".
    for label, scope in layers:
        value = scope.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        resolved = buildroot / interpolate(value, buildroot, home)
        candidates.append((resolved, label))
        effective = resolved
        source = label

    env_name = ENV_OVERRIDES.get(name)
    env_value = os.environ.get(env_name) if env_name else None
    if env_value and env_value.strip():
        resolved = buildroot / env_value
        candidates.append((resolved, f"env:{env_name}"))
        effective = resolved
        source = f"env:{env_name}"

    return effective, source, candidates


def directory_stats(path: Path, warnings: list[str]) -> dict[str, Any]:
    """Sum file sizes, counting each inode once.

    PEX caches hardlink installed wheels into every venv that uses them, so
    summing file sizes without deduplicating inodes overstates a pex root
    several-fold and makes size-based limits fire on bytes that do not exist.

    This is not identical to `du`: it sums `st_size` rather than allocated
    blocks and ignores directory inodes, so sparse files read high and the
    total will not match `du -s` exactly.
    """
    empty = {"size_bytes": 0, "apparent_size_bytes": 0, "file_count": 0, "newest_mtime": None}
    # Following symlinks on purpose: relocating a cache to a bigger disk and
    # leaving a symlink behind is normal, and such a cache must still be
    # measured. Deleting through the symlink stays refused.
    try:
        is_dir = stat.S_ISDIR(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return empty
    except OSError as exc:
        warnings.append(f"Could not measure {path}: {exc}")
        return empty
    if not is_dir:
        warnings.append(f"{path} is not a directory; skipping size traversal.")
        return empty

    total = 0
    apparent = 0
    file_count = 0
    newest: float | None = None
    seen_inodes: set[tuple[int, int]] = set()

    for root, _, files in os.walk(
        path, onerror=lambda exc: warnings.append(f"Could not traverse {exc.filename}: {exc}")
    ):
        for filename in files:
            item = Path(root) / filename
            try:
                stat_result = item.lstat()
            except OSError as exc:
                warnings.append(f"Could not stat {item}: {exc}")
                continue
            file_count += 1
            apparent += stat_result.st_size
            if newest is None or stat_result.st_mtime > newest:
                newest = stat_result.st_mtime
            if stat_result.st_nlink > 1:
                key = (stat_result.st_dev, stat_result.st_ino)
                if key in seen_inodes:
                    continue
                seen_inodes.add(key)
            total += stat_result.st_size

    return {
        "size_bytes": total,
        "apparent_size_bytes": apparent,
        "file_count": file_count,
        "newest_mtime": newest,
    }


def remove_directory_via_nuke(path: Path, warnings: list[str]) -> str:
    if not path.exists():
        return "missing"
    if not path.is_dir() or path.is_symlink():
        warnings.append(f"{path} is not a directory; refusing to delete it.")
        return "skipped"

    try:
        nuke_root = Path(tempfile.mkdtemp(prefix=f"{path.name}.nuke.", dir=path.parent))
        path.rename(nuke_root / path.name)
        shutil.rmtree(nuke_root)
    except OSError as exc:
        warnings.append(f"Could not delete {path}: {exc}")
        return "error"
    return "deleted"


def parse_limits(raw_limits: list[str]) -> dict[str, int]:
    limits: dict[str, int] = {}
    for raw_limit in raw_limits:
        if "=" not in raw_limit:
            raise ValueError(f"Invalid limit {raw_limit!r}; expected NAME=MB.")
        name, raw_mb = raw_limit.split("=", 1)
        if name not in CACHE_NAMES:
            raise ValueError(f"Unknown cache {name!r}; expected one of {', '.join(CACHE_NAMES)}.")
        if name in limits:
            raise ValueError(f"Duplicate limit for {name!r}.")
        try:
            limit_mb = int(raw_mb)
        except ValueError as exc:
            raise ValueError(f"Invalid MB value for {name!r}: {raw_mb!r}.") from exc
        if limit_mb < 0:
            raise ValueError(f"Limit for {name!r} must be non-negative.")
        limits[name] = limit_mb
    return limits


def _size_fields(stats: dict[str, Any]) -> dict[str, Any]:
    size_bytes = int(stats["size_bytes"])
    return {
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / BYTES_PER_MB, 3),
        "apparent_size_bytes": int(stats["apparent_size_bytes"]),
        "file_count": int(stats["file_count"]),
        "newest_mtime": stats["newest_mtime"],
    }


def inspect_cache(
    name: str,
    path: Path,
    source: str,
    limit_mb: int | None,
    apply: bool,
    warnings: list[str],
) -> dict[str, Any]:
    exists_before = path.exists()
    stats = directory_stats(path, warnings)
    size_bytes = int(stats["size_bytes"])
    over_limit = False if limit_mb is None else size_bytes > limit_mb * BYTES_PER_MB

    action = "report"
    if limit_mb is not None and over_limit:
        action = remove_directory_via_nuke(path, warnings) if apply else "would_delete"
    elif not exists_before:
        action = "missing"

    return {
        "name": name,
        "path": str(path),
        "source": source,
        "exists": path.exists(),
        "exists_before": exists_before,
        "limit_mb": limit_mb,
        "over_limit": over_limit,
        "action": action,
        **_size_fields(stats),
    }


def inspect_reported_dir(name: str, path: Path, kind: str, warnings: list[str]) -> dict[str, Any]:
    """Report-only entry. Never deleted by --apply."""
    stats = directory_stats(path, warnings)
    return {
        "name": name,
        "path": str(path),
        "kind": kind,
        "exists": _exists(path),  # None = could not be inspected
        **_size_fields(stats),
    }


def _exists(path: Path) -> bool | None:
    """Whether path exists (following symlinks); None when it cannot be inspected."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None
    return True


def _has_entries(path: Path, warnings: list[str]) -> bool | None:
    """True or False, or None when the directory cannot be listed."""
    try:
        with os.scandir(path) as entries:
            return any(True for _ in entries)
    except OSError as exc:
        warnings.append(f"Could not list {path}: {exc}")
        return None


def _is_dir(path: Path, warnings: list[str]) -> bool | None:
    """Whether path is a directory (following symlinks); None means unknown.

    Not Path.is_dir(): before Python 3.14 it raises on a permission error, and
    from 3.14 on it returns False, which would make an unreadable cache look
    empty and a prune look safe.
    """
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        warnings.append(f"Could not inspect {path}: {exc}")
        return None


def _traversable(path: Path, depth: int, warnings: list[str]) -> bool:
    """Whether every entry `depth` levels below path can be listed and stat'ed.

    Pex enumerates root entries by looking up each child of a shard (and the
    venvs short-link index below it); a shard it can list but not search
    hides those entries from it, and with them the dependencies they use.
    """
    try:
        with os.scandir(path) as listing:
            entries = list(listing)
        for entry in entries:
            entry.stat(follow_symlinks=False)
            if depth > 1 and entry.is_dir(follow_symlinks=False) and not _traversable(
                Path(entry.path), depth - 1, warnings
            ):
                return False
    except OSError as exc:
        warnings.append(f"Could not traverse {path}: {exc}")
        return False
    return True


def populated_shards(root: Path, kind: str, warnings: list[str]) -> list[str]:
    """Version shards of one pex cache kind that hold anything, as "<kind>/<version>".

    A shard that cannot be inspected is reported with a trailing "?" (or as
    "<kind>/?" when even its name is unknown); so is a root-entry shard whose
    entries cannot be traversed two levels down. Such a name never equals a shard
    pex3 reads, so a prune check built on it fails closed.
    """
    base = root / kind
    state = _is_dir(base, warnings)
    if state is False:
        return []
    if state is None:
        return [f"{kind}/?"]
    try:
        children = sorted(base.iterdir())
    except OSError as exc:
        warnings.append(f"Could not list {base}: {exc}")
        return [f"{kind}/?"]
    shards: list[str] = []
    for child in children:
        state = _is_dir(child, warnings)
        if state is False:
            continue
        has_entries = _has_entries(child, warnings) if state else None
        if has_entries and kind in PEX_ROOT_ENTRY_KINDS and not _traversable(child, 2, warnings):
            has_entries = None
        if has_entries is None:
            shards.append(f"{kind}/{child.name}?")
        elif has_entries:
            shards.append(f"{kind}/{child.name}")
    return shards


def populated_layout_shards(root: Path, warnings: list[str]) -> list[str]:
    """Root-entry shards of a pex root that hold anything."""
    return [shard for kind in PEX_ROOT_ENTRY_KINDS for shard in populated_shards(root, kind, warnings)]


def leaked_resolver_staging(root: Path, warnings: list[str]) -> dict[str, Any]:
    """Resolve staging dirs under `downloads/<n>/.tmp/`.

    Pex removes a `resolver_download.*` directory when the resolve exits
    cleanly; a run that ends abruptly mid-resolve leaves it behind, and nothing bounds
    or collects it. A live resolve also owns one, so this is a report only.
    `complete` is False when part of `downloads` could not be read, so the
    count may be low.
    """
    downloads = root / "downloads"
    found: list[Path] = []
    state = _is_dir(downloads, warnings)
    complete = state is not None
    if state:
        try:
            versions = sorted(downloads.iterdir())
        except OSError as exc:
            warnings.append(f"Could not list {downloads}: {exc}")
            versions = []
            complete = False
        for version in versions:
            staging_parent = version / ".tmp"
            parent_state = _is_dir(staging_parent, warnings)
            if parent_state is None:
                complete = False
                continue
            if not parent_state:
                continue
            try:
                found.extend(
                    sorted(path for path in staging_parent.iterdir() if path.name.startswith("resolver_download."))
                )
            except OSError as exc:
                warnings.append(f"Could not list {staging_parent}: {exc}")
                complete = False
    dirs: list[Path] = []
    for path in found:
        try:
            if stat.S_ISDIR(path.lstat().st_mode):
                dirs.append(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            warnings.append(f"Could not inspect {path}: {exc}")
            complete = False
    size = 0
    oldest: float | None = None
    for path in dirs:
        size += int(directory_stats(path, warnings)["size_bytes"])
        try:
            mtime = path.lstat().st_mtime
        except OSError:
            continue
        oldest = mtime if oldest is None else min(oldest, mtime)
    return {
        "count": len(dirs),
        "complete": complete,
        "size_bytes": size,
        "size_mb": round(size / BYTES_PER_MB, 3),
        "oldest_mtime": oldest,
        "paths": [str(path) for path in dirs[:STAGING_PATHS_REPORTED]],
    }


def _split_command(raw: str) -> list[str]:
    """Split a command line; ValueError when quoting is unbalanced.

    POSIX splitting would eat the backslashes of a Windows path, so Windows
    uses non-POSIX mode, which keeps quotes on the parts; they are stripped.
    """
    if os.name != "nt":
        return shlex.split(raw)
    parts = []
    for part in shlex.split(raw, posix=False):
        if len(part) >= 2 and part[0] == part[-1] and part[0] in "\"'":
            part = part[1:-1]
        parts.append(part)
    return parts


def pex3_layout(pex3: str, warnings: list[str]) -> dict[str, str] | None:
    """Ask a pex3 which version shard of each cache kind it reads.

    Returns {kind: "<kind>/<version>"} from `pex3 cache info`, which is pointed
    at an empty temporary pex root so no real cache is walked or written. (The
    command itself may download or install pex, e.g. through uvx.) Returns None
    when the answer is unusable.
    """
    skipped = "the prune check was skipped."
    try:
        command = _split_command(pex3)
    except ValueError as exc:
        warnings.append(f"Could not parse --pex3 {pex3!r}: {exc}; {skipped}")
        return None
    if not command:
        warnings.append(f"--pex3 was empty; {skipped}")
        return None
    argv = [*command, "cache", "info", "--pex-root", "<empty temporary root>"]
    try:
        with tempfile.TemporaryDirectory(prefix="pex3-layout.") as tmp:
            argv[-1] = str(Path(tmp) / "probe")
            completed = subprocess.run(
                argv,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=PEX3_TIMEOUT_SECONDS,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        warnings.append(f"Could not run {' '.join(argv)}: {exc}; {skipped}")
        return None
    if completed.returncode != 0:
        details = (completed.stderr or completed.stdout).strip().splitlines()
        suffix = f" ({details[-1]})" if details else ""
        warnings.append(f"`{' '.join(command)} cache info` exited {completed.returncode}{suffix}; {skipped}")
        return None

    layout: dict[str, str] = {}
    for line in completed.stdout.splitlines():
        match = PEX3_SHARD_LINE.match(line.strip())
        if match:
            layout[match.group(1)] = f"{match.group(1)}/{match.group(2)}"
    if not all(kind in layout for kind in PEX_ROOT_ENTRY_KINDS):
        warnings.append(f"Could not read the cache layout from `{' '.join(command)} cache info`; {skipped}")
        return None
    return layout


def prune_check(root: Path, layout: dict[str, str] | None, warnings: list[str]) -> dict[str, Any]:
    """Whether `pex3 cache prune` with this layout is safe on this root.

    Unsafe when a populated root-entry shard is not one pex3 reads: it then
    sees the dependencies those entries use as unused and deletes them.
    Also unsafe when a cache kind or shard pex3 reads is a symlink out of the
    root (`shared_shards`): another root's entries may use what it deletes.
    Populated shards of other kinds that pex3 does not read are harmless but
    are never reclaimed by that prune (`unreached_shards`).
    """
    if layout is None:
        return {
            "pex3_reads": None,
            "unseen_shards": None,
            "unreached_shards": None,
            "shared_shards": None,
            "prune_safe": None,
        }
    unseen: list[str] = []
    unreached: list[str] = []
    for kind, read in sorted(layout.items()):
        for shard in populated_shards(root, kind, warnings):
            if shard != read:
                (unseen if kind in PEX_ROOT_ENTRY_KINDS else unreached).append(shard)
    # pex3 checks references only from this root's entries; a store that is a
    # symlink out of the root may also serve another root's entries.
    root_real = os.path.realpath(root)
    shared = [
        name
        for name in sorted({*layout, *layout.values()})
        if os.path.lexists(root / name)
        and not os.path.realpath(root / name).startswith(root_real + os.sep)
    ]
    return {
        "pex3_reads": [layout[kind] for kind in PEX_ROOT_ENTRY_KINDS],
        "unseen_shards": unseen,
        "unreached_shards": unreached,
        "shared_shards": shared,
        "prune_safe": not unseen and not shared,
    }


def inspect_literal_tilde(
    buildroot: Path, resolved: dict[str, tuple[Path, str, list[tuple[Path, str]]]], warnings: list[str]
) -> dict[str, Any] | None:
    """Report a directory literally named "~" in the build root.

    Pants creates one when a cache option starts with "~/". Report-only: it may
    hold a live cache.
    """
    literal = buildroot / "~"
    live = sorted(name for name, (path, _, _) in resolved.items() if _within(_real(path), _real(literal)))
    for name in live:
        path, source, _ = resolved[name]
        if name in CONFIG_KEYS and source != "default":
            warnings.append(
                f"{CONFIG_KEYS[name]} from {source} leads to {path}, inside a directory literally named "
                "\"~\": Pants does not expand \"~\", so every build root gets its own cache. Write "
                "%(homedir)s/... in a config file, or an absolute path in the environment."
            )
    # A symlink named "~" probably leads to the real home: do not walk it.
    if literal.is_symlink() or not literal.is_dir():
        return None
    entry = inspect_reported_dir("literal_tilde", literal, "literal_tilde", warnings)
    entry["live_caches"] = live
    warnings.append(
        f"{literal} is a directory literally named \"~\", not the home directory. Fix the option first and "
        "look at what it holds; then delete it only by this absolute path, never as an unquoted ~."
    )
    return entry


def build_report(
    cwd: Path, home: Path, limits: dict[str, int], apply: bool, pex3: str | None = None
) -> tuple[dict[str, Any], int]:
    warnings: list[str] = []
    # Not resolved: Pants matches `pantsrc_files.remove` entries against $HOME as spelled.
    home = Path.cwd() / home.expanduser()
    buildroot = find_buildroot(cwd)
    if buildroot is None:
        return (
            {
                "cwd": str(cwd.resolve()),
                "buildroot": None,
                "apply": apply,
                "home": str(home),
                "caches": [],
                "shadowed_caches": [],
                "literal_tilde_dir": None,
                "pex_roots": [],
                "warnings": ["No pants.toml found in current directory or parents."],
            },
            2,
        )

    if apply and not limits:
        warnings.append("--apply was provided without --limit; no cache directory will be deleted.")

    layers, config_trusted = config_layers(buildroot, home, warnings)
    pants_cache_root = platform_cache_dir(home) / "pants"
    defaults = {
        "launcher": default_launcher_cache(home),
        "named_caches": pants_cache_root / "named_caches",
        "local_store": pants_cache_root / "lmdb_store",
    }

    # Resolve every category before deleting anything, so the report describes
    # the state the caller decided against rather than the state after.
    resolved: dict[str, tuple[Path, str, list[tuple[Path, str]]]] = {
        name: resolve_cache_option(name, layers, defaults[name], buildroot, home) for name in CACHE_NAMES
    }
    effective_real = {_real(path) for path, _, _ in resolved.values()}

    literal_tilde = inspect_literal_tilde(buildroot, resolved, warnings)

    # Refuse deletion whenever the resolved location is not trustworthy: an
    # unreadable config silently falls back to defaults, and an unsupported
    # `%(...)s` substitution yields a path that does not exist. Deleting on
    # either basis targets a directory we never actually resolved.
    unresolved = sorted(
        {str(path) for path, _, _ in resolved.values() if has_unresolved_interpolation(path)}
    )
    if unresolved:
        warnings.append(
            "Unsupported config interpolation left placeholders in: "
            + ", ".join(unresolved)
            + ". Resolve with `pants --no-pantsd help-advanced global`."
        )
    unsafe = []
    for name in CACHE_NAMES:
        target = _real(resolved[name][0])
        kept = [buildroot, home, Path.home(), *(resolved[other][0] for other in CACHE_NAMES if other != name)]
        inside = sorted({str(path) for path in kept if _within(_real(path), target)})
        if inside:
            unsafe.append(name)
            warnings.append(f"{name} resolves to {target}, which contains {', '.join(inside)}.")
    confident = config_trusted and not unresolved and not unsafe
    if not confident:
        warnings.append(
            "Cache locations could not be resolved with confidence: do not delete a directory because "
            "this report calls it unused, and check `pants --no-pantsd help-advanced global` first."
        )
    if apply and not confident:
        apply = False
        warnings.append("--apply was disabled.")

    named_caches_path = resolved["named_caches"][0]
    pex_root_paths: list[tuple[str, Path, str]] = [
        ("named_caches_pex_root", named_caches_path / "pex_root", "pants_managed")
    ]
    pex_root_paths.extend(
        (f"user_pex_root_{index}", root, "user_managed") for index, root in enumerate(user_pex_roots(home))
    )
    pex_roots = [
        inspect_reported_dir(name, path, kind, warnings)
        for name, path, kind in pex_root_paths
        # Keep a root that cannot be inspected: its shards then read "?" and the prune check fails closed.
        if _is_dir(path, warnings) is not False
    ]
    # A pex root nested inside a cache category is removed along with it. Say so
    # rather than letting it vanish from the report.
    named_real = _real(named_caches_path)
    for entry in pex_roots:
        nested = _real(Path(str(entry["path"]))).startswith(named_real + os.sep)
        entry["inside_named_caches"] = nested
        if nested and limits.get("named_caches") is not None:
            entry["note"] = "deleted with named_caches when that limit is exceeded"

    layout = pex3_layout(pex3, warnings) if pex3 is not None and pex_roots else None
    leaked_roots: list[str] = []
    for entry in pex_roots:
        root = Path(str(entry["path"]))
        entry["layout_shards"] = populated_layout_shards(root, warnings)
        entry.update(prune_check(root, layout, warnings))
        entry["leaked_resolver_staging"] = leaked_resolver_staging(root, warnings)
        if entry["leaked_resolver_staging"]["count"]:
            leaked_roots.append(str(root))
        writer = (
            "the pex version Pants runs ([pex-cli].version)"
            if entry["kind"] == "pants_managed"
            else "the pex version that wrote this root"
        )
        if entry["prune_safe"] is False:
            consequence = (
                "Pants can then fail with `No module named 'pex'`"
                if entry["kind"] == "pants_managed"
                else "whatever uses those entries can then fail"
            )
            unseen = entry["unseen_shards"]
            reasons = []
            if unseen:
                reasons.append(
                    f"it cannot see the root entries in {', '.join(unseen)} (\"?\" = could not be inspected)"
                )
            if entry["shared_shards"]:
                reasons.append(
                    f"{', '.join(entry['shared_shards'])} lead out of the root and may serve another root's entries"
                )
            # Another writer helps only when the root holds a single other layout.
            mixed = any(shard in entry["pex3_reads"] for shard in entry["layout_shards"])
            other_layout = unseen and not mixed and not any(shard.endswith("?") for shard in unseen)
            remedy = (
                f"Check {writer} instead."
                if other_layout and not entry["shared_shards"]
                else "Skip this root until a fresh check reports it safe."
            )
            warnings.append(
                f"Do not run this pex3's `cache prune` on {root}: {'; '.join(reasons)}. It can treat "
                "dependencies those entries use (bootstraps, user code, installed wheels) as unused and "
                f"delete them; {consequence}. {remedy}"
            )
        elif entry["prune_safe"] and entry["unreached_shards"]:
            warnings.append(
                f"This pex3 does not read {', '.join(entry['unreached_shards'])} in {root}, so a prune "
                f"leaves them in place; {writer} would reach them."
            )

    if pex3 is None and any(entry["layout_shards"] for entry in pex_roots):
        warnings.append(
            "Before any `pex3 cache prune`, rerun with --pex3 '<that pex3 command>' "
            "to check that it can see every populated layout shard."
        )
    if leaked_roots:
        warnings.append(
            "Pex resolve staging found in: "
            + ", ".join(leaked_roots)
            + ". It is abandoned when the run that staged it ended abruptly, and live while a "
            "resolve is running. Remove `downloads/*/.tmp/resolver_download.*` only while no "
            "Pants or pex process is running."
        )

    shadowed_caches: list[dict[str, Any]] = []
    seen_shadowed: set[str] = set()
    for name in CACHE_NAMES:
        effective, source, candidates = resolved[name]
        for candidate, label in candidates:
            key = _real(candidate)
            if key in seen_shadowed or not candidate.exists():
                continue
            if has_unresolved_interpolation(candidate):
                continue
            # Never call a directory unused when it is, or contains, a live
            # cache: an ancestor of the effective path holds it, and deleting
            # it on this report's word would take the live cache with it.
            if any(_within(key, live) or _within(live, key) for live in effective_real):
                continue
            seen_shadowed.add(key)
            entry = inspect_reported_dir(name, candidate, "shadowed_by_config", warnings)
            entry["declared_by"] = label
            entry["effective_path"] = str(effective)
            entry["effective_source"] = source
            shadowed_caches.append(entry)

    # Deletion happens last: everything above describes the pre-deletion state.
    caches = [
        inspect_cache(name, resolved[name][0], resolved[name][1], limits.get(name), apply, warnings)
        for name in CACHE_NAMES
    ]

    if shadowed_caches:
        warnings.append(
            "Cache directories exist at locations the effective config does not use. "
            "Pants neither reads nor writes them; verify with "
            "`pants --no-pantsd help-advanced global` before deleting them. "
            "When one is a repo-local .pants.d path, keep .pants.d/workdir and .pants.d/pids."
        )

    return (
        {
            "cwd": str(cwd.resolve()),
            "buildroot": str(buildroot),
            "apply": apply,
            "home": str(home),
            "config_layers": [label for label, _ in layers],
            "config_trusted": config_trusted,
            "caches": caches,
            "shadowed_caches": shadowed_caches,
            "literal_tilde_dir": literal_tilde,
            "pex_roots": pex_roots,
            "warnings": warnings,
        },
        0,
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Report and optionally trim Pants cache directories.")
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="Directory to inspect from.")
    parser.add_argument(
        "--home",
        type=Path,
        default=Path.home(),
        help="Home directory used to resolve default global Pants cache paths.",
    )
    parser.add_argument(
        "--limit",
        action="append",
        default=[],
        metavar="NAME=MB",
        help=f"Delete only when NAME exceeds MB. Names: {', '.join(CACHE_NAMES)}.",
    )
    parser.add_argument("--apply", action="store_true", help="Delete cache directories that exceed explicit limits.")
    parser.add_argument(
        "--pex3",
        metavar="COMMAND",
        help=(
            "pex3 command you intend to prune with, e.g. 'pex3' or "
            "'uvx --from pex[management]==2.95.1 pex3'. Reports per pex root whether its "
            "`cache prune` can see every populated layout shard (prune_safe)."
        ),
    )
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")
    args = parser.parse_args(argv)
    try:
        args.limits = parse_limits(args.limit)
    except ValueError as exc:
        parser.error(str(exc))
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    result, exit_code = build_report(args.cwd, args.home, args.limits, args.apply, args.pex3)
    indent = 2 if args.pretty else None
    print(json.dumps(result, indent=indent, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
