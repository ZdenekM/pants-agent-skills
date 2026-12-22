#!/usr/bin/env python3
"""Report and optionally trim Pants cache directories.

The default mode is read-only. Deletion only happens with --apply and an
explicit --limit for the cache category that is over the limit.

Cache locations are resolved the way Pants resolves them for a run from the
build root: `pants.toml`, then any `pantsrc_files` that exist, then `PANTS_*`
environment variables. A form this helper does not read, or Pants rejects, is
reported and disables --apply; command-line flags are not seen. A repo's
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
from typing import Any, List, Tuple

from pants_repo_probe import find_buildroot, load_toml


CACHE_NAMES = ("launcher", "named_caches", "local_store")
BYTES_PER_MB = 1024 * 1024

# The placeholder syntax and the common list syntax of Pants' option parser
# (src/rust/options/src/{config,parse}.rs). Rarer list forms are refused.
PLACEHOLDER = re.compile(r"%\(([a-zA-Z0-9_.]+)\)s")
# Names Pants defines and this helper does not.
UNSUPPORTED_PLACEHOLDERS = {"user", "pants_workdir", "pants_distdir"}
_WS = r"[ \t\r\n]*"
_STRING = r"""(?:"[^"\\]*"|'[^'\\]*')"""
LIST_SYNTAX = re.compile(rf"{_WS}([+-]?){_WS}\[{_WS}(?:{_STRING}{_WS}(?:,{_WS}{_STRING}{_WS})*(?:,{_WS})?)?\]{_WS}")

CONFIG_KEYS = {
    "named_caches": "named_caches_dir",
    "local_store": "local_store_dir",
}
CONFIG_OPTIONS = (*CONFIG_KEYS.values(), "pantsrc", "pantsrc_files")

# Environment variables that decide where a cache is.
CACHE_VARIABLE = re.compile(
    r"\b(?:PANTS_(?:GLOBAL_)?(?:LOCAL_STORE_DIR|NAMED_CACHES_DIR|PANTSRC(?:_FILES)?|(?:PANTS_)?CONFIG_FILES)"
    r"|XDG_CACHE_HOME|SCIE_BASE)\b"
)

# Variables the launcher sets itself, whatever their value here.
LAUNCHER_VARIABLE = re.compile(
    r"SCIE(?:_.*)?|_?PANTS_(?:(?:DEBUGPY_)?VERSION|DEBUG|BIN_NAME|BUILDROOT_OVERRIDE|SERVER_EXE|FREE_THREADED|TOML)"
)

# Pex roots are version-sharded: `unzipped_pexes/<v>` and `venvs/<v>` hold the
# root entries, while the bootstraps and user code they point at live in
# unversioned directories. `pex3 cache prune` only enumerates the shards of its
# own version, so any other populated shard makes its "unused" verdict wrong.
PEX_ROOT_ENTRY_KINDS = ("unzipped_pexes", "venvs")

# A shard line of `pex3 cache info`, e.g. "Virtual Environments: venvs/3".
PEX3_SHARD_LINE = re.compile(r"^[A-Za-z][^:]*: ([a-z_]+)[\\/]([0-9]+)$")  # "\\" on Windows

PEX3_TIMEOUT_SECONDS = 120
STAGING_PATHS_REPORTED = 20


def pants_environment() -> dict[str, str]:
    """The environment as Pants reads it: a value that is not UTF-8 counts as unset."""
    return {name: value for name, value in os.environ.items() if _is_utf8(name) and _is_utf8(value)}


def _is_utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def pants_cache_dir(buildroot: Path, home: Path) -> Path:
    """Where Pants keeps its caches by default: the same rule on every OS.

    `default_cache_path` in Pants' Rust `fs` crate; no "~" expansion, and a
    relative value is relative to the build root.
    """
    return buildroot / (pants_environment().get("XDG_CACHE_HOME") or home / ".cache") / "pants"


def platform_cache_dir(home: Path) -> Path:
    """The OS cache directory, which the launcher and pex use, but Pants does not."""
    if sys.platform == "darwin":
        return home / "Library" / "Caches"
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        return Path(local_app_data) if local_app_data else home / "AppData" / "Local"
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg and xdg.strip() and os.path.isabs(xdg):
        return Path(xdg)
    return home / ".cache"


def default_launcher_cache(buildroot: Path, home: Path, problems: list[str]) -> Path:
    # The scie launcher stores its bootstraps under SCIE_BASE when set.
    scie_base = os.environ.get("SCIE_BASE")
    if scie_base is None:
        scie_base = str(platform_cache_dir(home) / "nce")
    if "{" in scie_base or not _is_utf8(scie_base):
        problems.append(f"The launcher cache {scie_base!r} holds a placeholder or is not UTF-8.")
    # It replaces a "~" component, wherever it stands, with the home directory.
    parts = Path(scie_base).parts
    if "~" in parts:
        last = len(parts) - 1 - parts[::-1].index("~")
        return home.joinpath(*parts[last + 1 :])
    return buildroot / scie_base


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


def interpolate(value: Any, replacements: dict[str, str]) -> Any:
    """Substitute `%(name)s` placeholders as Pants does in config files.

    Config files only: Pants takes `PANTS_*` environment values literally. It
    expands neither "~" nor "$VAR" in either place. An unknown name, which Pants
    rejects, keeps its placeholder, so that deletion is refused.
    """
    if isinstance(value, dict):
        return {key: interpolate(item, replacements) for key, item in value.items()}
    if isinstance(value, list):
        return [interpolate(item, replacements) for item in value]
    if not isinstance(value, str):
        return value
    # A replacement may hold placeholders itself. The bounds stop a cycle; the
    # length is above what one environment variable can hold.
    for _ in range(20):
        expanded = PLACEHOLDER.sub(lambda match: replacements.get(match.group(1), match.group(0)), value)
        if expanded == value or len(expanded) > 200_000:
            break
        value = expanded
    return value


def _placeholders(value: Any) -> list[str]:
    return PLACEHOLDER.findall(json.dumps(value, default=str))


def _env_dependencies(value: Any, replacements: dict[str, str]) -> set[str]:
    """The environment variables a value depends on, also through other placeholders."""
    seen: set[str] = set()
    queue = _placeholders(value)
    while queue:
        name = queue.pop()
        if name not in seen:
            seen.add(name)
            queue += _placeholders(replacements.get(name, ""))
    return {name[4:] for name in seen if name.startswith("env.")}


def _contains(outer: Path, inner: Path) -> bool:
    """Whether outer is inner or one of its parents, also under another spelling."""
    inner_real = _real(inner)
    if _within(inner_real, _real(outer)):
        return True
    # A case-insensitive file system gives one directory several names.
    for path in (Path(inner_real), *Path(inner_real).parents):
        try:
            if os.path.samefile(outer, path):
                return True
        except OSError:
            continue
    return False


def _within(inner: str, outer: str) -> bool:
    return inner == outer or inner.startswith(outer.rstrip(os.sep) + os.sep)


def _real(path: Path) -> str:
    """Normalized identity of a path, for comparing two spellings of one dir.

    Home directories and build roots are commonly symlinks, so raw Path
    equality reports the live cache as a stale duplicate of itself.
    """
    return os.path.realpath(str(path))


def env_option(name: str) -> tuple[str, str] | None:
    """The environment variable that sets a global option, and its value.

    The first name present wins, even when its value is empty.
    """
    upper = name.upper()
    names = [f"PANTS_GLOBAL_{upper}", f"PANTS_{upper}"]
    if upper.startswith("PANTS_"):
        names.append(upper)
    env = pants_environment()
    return next(((env_name, env[env_name]) for env_name in names if env_name in env), None)


ListEdit = Tuple[str, List[str]]  # ("replace" | "add" | "remove", items)


def parse_list_edits(value: Any) -> list[ListEdit] | None:
    """The edits a list option value stands for; None when Pants or this helper cannot read it."""
    if isinstance(value, str):
        if value.startswith("@") or "\\" in value:
            return None
        if not re.match(r"[ \t\r\n]|[+-]?[\[(]", value):
            return [("add", [value])]  # no list syntax: one literal item, "+x" included
        match = LIST_SYNTAX.fullmatch(value)
        if not match:
            return None
        action = {"": "replace", "+": "add", "-": "remove"}[match.group(1)]
        return [(action, [item[1:-1] for item in re.findall(_STRING, value)])]
    if isinstance(value, dict):
        if not value or not set(value) <= {"add", "remove"}:
            return None
        edits = [(action, value[action]) for action in ("add", "remove") if action in value]
    else:
        edits = [("replace", value)]
    for _, items in edits:
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            return None
    return edits


def apply_list_edits(default: list[str], edits: list[ListEdit]) -> list[str]:
    """Edits accumulate over every source; after the last replacement, removals win over additions."""
    result = list(default)
    removed: set[str] = set()
    for action, items in edits:
        if action == "replace":
            result, removed = list(items), set()
        elif action == "add":
            result.extend(items)
        else:
            removed.update(items)
    return [item for item in result if item not in removed]


def read_config(path: Path, buildroot: Path, home: Path, problems: list[str]) -> dict[str, Any]:
    """The options of one config file this helper needs, with placeholders substituted.

    `pantsrc_files` is a list of edits, `env_names` the environment variables the
    options depend on. Anything Pants would reject, or this
    helper cannot read, is a problem and is left out.
    """
    parsed = load_toml(path, problems)
    # A string of the same section, or else of [DEFAULT], can be used as a placeholder.
    builtins = {f"env.{name}": value for name, value in pants_environment().items()}
    builtins.update(buildroot=str(buildroot), homedir=str(home))
    sections: dict[str, dict[str, Any]] = {}
    unknown: set[str] = set()
    env_names: set[str] = set()
    for name, section in {"DEFAULT": {}, "GLOBAL": {}, **parsed}.items():
        if not isinstance(section, dict):
            problems.append(f"{path}: {name} is not a table. Pants rejects it.")
            section = {}
        replacements = dict(builtins)
        for source in (parsed.get("DEFAULT"), section):
            if isinstance(source, dict):
                replacements.update({key: value for key, value in source.items() if isinstance(value, str)})
        try:
            sections[name] = interpolate(section, replacements)
            unknown.update(_placeholders(sections[name]))
        except RecursionError:
            problems.append(f"{path}: {name} is nested too deeply for this helper.")
            sections[name] = {}
        if name in ("DEFAULT", "GLOBAL"):
            options_used = [section[key] for key in CONFIG_OPTIONS if key in sections[name]]
            env_names |= _env_dependencies(options_used, replacements)
    # Pants rejects the whole file over one unknown name, wherever it is used.
    unset = sorted(name[4:] for name in unknown if name.startswith("env."))
    if unset:
        problems.append(
            f"{path} uses environment variables not set here: {', '.join(unset)}. Pants rejects an unset one."
        )
    undefined = sorted(name for name in unknown - UNSUPPORTED_PLACEHOLDERS if not name.startswith("env."))
    if undefined:
        problems.append(f"{path} uses undefined or circular placeholders: {', '.join(undefined)}. Pants rejects it.")

    def unreadable(key: str) -> None:
        problems.append(f"{path}: {key} has a value that Pants rejects or this helper cannot read.")

    used: list[dict[str, Any]] = []
    for name in ("DEFAULT", "GLOBAL"):
        readable = {}
        for key in CONFIG_OPTIONS:
            value = sections[name].get(key)
            if value is None:
                continue
            names = _placeholders(value)
            unsupported = sorted(UNSUPPORTED_PLACEHOLDERS.intersection(names))
            if unsupported:
                problems.append(f"{path}: unsupported config interpolation of {', '.join(unsupported)} in {key}.")
            elif "\\u0000" in json.dumps(value, default=str):
                unreadable(key)
            elif not names:  # any other name was reported above
                readable[key] = value
        used.append(readable)

    options: dict[str, Any] = {"env_names": env_names}
    scalars = {**used[0], **used[1]}
    for key in CONFIG_KEYS.values():
        if key in scalars:
            if is_plain_string(scalars[key]):
                options[key] = scalars[key]
            else:
                unreadable(key)
    if "pantsrc" in scalars:
        options["pantsrc"] = parse_bool(scalars["pantsrc"])
        if options["pantsrc"] is None:
            unreadable("pantsrc")
    options["pantsrc_files"] = []
    for section in used:
        if "pantsrc_files" in section:
            edits = parse_list_edits(section["pantsrc_files"])
            if edits is None:
                unreadable("pantsrc_files")
            options["pantsrc_files"] += edits or []
    return options


def check_launcher_files(buildroot: Path, env_names: set[str], problems: list[str]) -> None:
    """Refuse when a file the launcher loads into the environment may move a cache.

    The launcher sources `.pants.bootstrap` and loads the nearest `.env`. Neither
    is run or quoted here: naming a variable that decides a cache path is enough.
    A script that `.pants.bootstrap` sources is not followed.
    """

    def is_file(path: Path) -> bool | None:
        try:
            return stat.S_ISREG(os.stat(path).st_mode)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return None

    # A directory of that name, such as a virtual environment, is passed over.
    dotenv = [folder / ".env" for folder in (buildroot, *buildroot.parents) if is_file(folder / ".env") is not False]
    for path in (buildroot / ".pants.bootstrap", *dotenv[:1]):
        if is_file(path) is False:
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            problems.append(f"Could not read {path}, which the Pants launcher loads: {exc}")
            continue
        text = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
        found = set(CACHE_VARIABLE.findall(text))
        # `$NAME` and `${NAME}` only read a variable; any other use may change it.
        for name in {"HOME", *env_names}:
            if re.search(rf"(?<![\w$])(?:(?<!\$\{{){name}\b|{name}:=)", text):
                found.add(name)
        if found:
            problems.append(
                f"{path} mentions {', '.join(sorted(found))}. The Pants launcher loads that file, this helper does "
                "not. Rerun with those variables set as the file sets them to see the real paths; --apply stays "
                "disabled while the file names them."
            )


def is_plain_string(value: Any) -> bool:
    """False also for "@file", which makes Pants read the value from a file."""
    return isinstance(value, str) and not value.startswith("@")


def parse_bool(value: Any) -> bool | None:
    if isinstance(value, str):
        return {"true": True, "false": False}.get(value.lower())
    return value if isinstance(value, bool) else None


def config_layers(buildroot: Path, home: Path, problems: list[str]) -> list[tuple[str, dict[str, Any]]]:
    """Config sources in Pants precedence order, lowest first.

    Whatever makes the result uncertain is added to `problems`: resolution then
    falls back to a guess, so deletion must be refused.
    """

    def env_list_edits(name: str) -> list[ListEdit]:
        found = env_option(name)
        edits = parse_list_edits(found[1]) if found else []
        if edits is None:
            problems.append(f"{found[0]} has a value that Pants rejects or this helper cannot read.")
        return edits or []

    default_config = str(buildroot / "pants.toml")
    layers: list[tuple[str, dict[str, Any]]] = []
    env_config = env_option("pants_config_files")
    for raw_config in apply_list_edits([default_config], env_list_edits("pants_config_files")):
        config_path = buildroot / raw_config
        if _exists(os.path.join(buildroot, raw_config)) is False:  # Path would drop a trailing "/"
            origin = env_config[0] if env_config else "The build root"
            problems.append(f"{origin} names {raw_config}, which does not exist (\"~\" is not expanded).")
            continue
        layers.append((str(config_path), read_config(config_path, buildroot, home, problems)))

    enabled = True
    rc_edits: list[ListEdit] = []
    for _, options in layers:
        enabled = options.get("pantsrc", enabled)
        rc_edits += options["pantsrc_files"]
    env_pantsrc = env_option("pantsrc")
    if env_pantsrc:
        enabled = parse_bool(env_pantsrc[1])
        if enabled is None:
            problems.append(f"{env_pantsrc[0]} is neither true nor false. Pants rejects it.")
    rc_edits += env_list_edits("pantsrc_files")
    if enabled is False:
        return layers

    def existing_rc_files(home_rc: str, expand: bool) -> list[Path]:
        files = apply_list_edits(["/etc/pantsrc", home_rc, ".pants.rc"], rc_edits)  # later files win
        names = [os.path.join(buildroot, expand_tilde(raw, home) if expand else raw) for raw in files if raw]
        paths = [Path(name) for name in names if _exists(name) is not False]
        # Of a repeated file only the last position matters.
        return [path for index, path in enumerate(paths) if path not in paths[index + 1 :]]

    # Since 2.25 Pants expands "~" in its built-in default before `.add`/`.remove`
    # apply, and never in a configured entry; older versions expanded the final list.
    rc_paths = existing_rc_files(str(home / ".pants.rc"), expand=False)
    if rc_paths != existing_rc_files("~/.pants.rc", expand=True):
        problems.append(
            "Which pantsrc_files apply depends on the Pants version: 2.25 and newer do not expand \"~\" "
            "in a configured entry, older ones do. This report assumes 2.25 or newer. List the files as "
            "%(homedir)s/... in pants.toml, or as absolute paths in the environment."
        )
    for rc_path in rc_paths:
        layers.append((str(rc_path), read_config(rc_path, buildroot, home, problems)))
    return layers


def resolve_cache_option(
    name: str,
    layers: list[tuple[str, dict[str, Any]]],
    default: Path,
    buildroot: Path,
    problems: list[str],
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
    values = [(label, options[key]) for label, options in layers if key in options]
    env_value = env_option(key)
    if env_value and is_plain_string(env_value[1]):
        values.append((f"env:{env_value[0]}", env_value[1]))
    elif env_value:
        problems.append(f"{env_value[0]} has a value that Pants rejects or this helper cannot read.")
    for label, value in values:
        candidates.append((buildroot / value, label))
        effective, source = candidates[-1]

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
    confident: bool,
    warnings: list[str],
) -> dict[str, Any]:
    exists_before = _exists(path)  # None = could not be inspected
    stats = directory_stats(path, warnings)
    size_bytes = int(stats["size_bytes"])
    over_limit = False if limit_mb is None else size_bytes > limit_mb * BYTES_PER_MB

    action = "report"
    if limit_mb is not None and over_limit:
        if apply:
            action = remove_directory_via_nuke(path, warnings)
        elif confident:
            action = "would_delete"
    elif exists_before is False:
        action = "missing"

    return {
        "name": name,
        "path": str(path),
        "source": source,
        "exists": _exists(path),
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


def _exists(path: Path | str) -> bool | None:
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

    problems: list[str] = []
    layers = config_layers(buildroot, home, problems)
    env_names = {name for _, options in layers for name in options.get("env_names", ())}
    check_launcher_files(buildroot, env_names, problems)
    launcher_names = sorted(name for name in env_names if LAUNCHER_VARIABLE.fullmatch(name))
    if launcher_names:
        problems.append(f"A cache path depends on {', '.join(launcher_names)}, which the Pants launcher sets itself.")
    if sys.getfilesystemencoding().lower() not in ("utf-8", "utf8"):
        problems.append("Python does not read file names as UTF-8 here, as Pants does. Rerun with PYTHONUTF8=1.")
    pants_cache_root = pants_cache_dir(buildroot, home)
    defaults = {
        "launcher": default_launcher_cache(buildroot, home, problems),
        "named_caches": pants_cache_root / "named_caches",
        "local_store": pants_cache_root / "lmdb_store",
    }

    # Resolve every category before deleting anything, so the report describes
    # the state the caller decided against rather than the state after.
    resolved: dict[str, tuple[Path, str, list[tuple[Path, str]]]] = {
        name: resolve_cache_option(name, layers, defaults[name], buildroot, problems) for name in CACHE_NAMES
    }
    config_trusted = not problems
    warnings.extend(problems)

    literal_tilde = inspect_literal_tilde(buildroot, resolved, warnings)

    # Refuse deletion whenever the resolved location is not trustworthy: a value
    # that could not be read falls back to a lower layer or the default, so
    # deleting would target a directory we never actually resolved.
    unsafe = []
    protected = [buildroot, home, Path.home()]
    for name in CACHE_NAMES:
        target = _real(resolved[name][0])
        kept = [*protected, *(resolved[other][0] for other in CACHE_NAMES if other != name)]
        inside = sorted({str(path) for path in kept if _contains(resolved[name][0], path)})
        if inside:
            unsafe.append(name)
            warnings.append(f"{name} resolves to {target}, which contains {', '.join(inside)}.")
    confident = config_trusted and not unsafe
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
            if key in seen_shadowed or _exists(candidate) is False:
                continue
            # Never call a directory unused when it is, or contains, a live
            # cache: an ancestor of the effective path holds it, and deleting
            # it on this report's word would take the live cache with it.
            if any(_contains(candidate, live) or _contains(live, candidate) for live, _, _ in resolved.values()):
                continue
            # An overridden option may have named the build root itself.
            if any(_contains(candidate, path) for path in protected):
                continue
            seen_shadowed.add(key)
            entry = inspect_reported_dir(name, candidate, "shadowed_by_config", warnings)
            entry["declared_by"] = label
            entry["effective_path"] = str(effective)
            entry["effective_source"] = source
            shadowed_caches.append(entry)

    # Deletion happens last: everything above describes the pre-deletion state.
    caches = [
        inspect_cache(name, resolved[name][0], resolved[name][1], limits.get(name), apply, confident, warnings)
        for name in CACHE_NAMES
    ]

    if shadowed_caches and confident:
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
