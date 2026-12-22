# Changelog

Versions of the installable `skills/pants/` bundle. The bundle's `VERSION`
file holds the current one; a release bumps it here and in `VERSION` together
and is tagged `v<version>`.

## [Unreleased]

## [0.2.1] - 2026-12-22

- `pants_cache_maintenance.py` reads more configuration as Pants does; before, it
  could report, and with `--apply` delete, a directory Pants does not use:
  - the default `named_caches_dir` and `local_store_dir` on macOS are under
    `$XDG_CACHE_HOME/pants` or `~/.cache/pants`, not `~/Library/Caches`;
  - `PANTS_GLOBAL_*` names win over the short ones, and a variable set to an empty
    string counts as set;
  - a list value without brackets (`PANTS_CONFIG_FILES=pants.ci.toml`) adds one
    entry, `-[...]` removes entries, and list edits accumulate over config files;
  - options in `[DEFAULT]` apply when `[GLOBAL]` does not set them;
  - a `~` in `SCIE_BASE` is expanded, and an environment value that is not UTF-8
    counts as unset.
- `%(name)s` placeholders defined in `[DEFAULT]` or in the same section are resolved,
  and a `%(...)s` in a `PANTS_*` variable is taken literally. Before, both disabled
  `--apply`.
- It refuses `--apply` for forms it does not read: `@file` values, tuples, chained
  edits (`+[...],-[...]`) and backslash escapes in a list string, values Pants
  rejects, and a `.pants.bootstrap` or `.env` that names a variable deciding a cache
  path.
- When it is not certain where the caches are, the report no longer says
  `would_delete` or that Pants does not use a shadowed directory. The build root and
  the home directory are never listed as shadowed caches.

## [0.2.0] - 2026-12-22

- `pants_cache_maintenance.py` resolves paths as Pants does: no `~` or `$VAR`
  expansion in `local_store_dir`, `named_caches_dir`, a configured
  `pantsrc_files`, or `PANTS_CONFIG_FILES`, and no `%(...)s` substitution in
  `PANTS_*` values. Before, it could report, and with `--apply` delete, a
  directory Pants does not use. `PEX_ROOT` is still expanded.
- It reports a directory literally named `~` in the build root as
  `literal_tilde_dir`. It refuses `--apply` when the rc files in effect depend on
  the Pants version, when a config file is missing or unreadable, when a
  `%(env.X)s` variable is unset (before, `--apply` could then delete the build
  root), and when a cache path contains the build root, the home directory, or
  another cache.
- References: what is in a Python test's cache key and how to compare two runs,
  broad dependencies through a package-root `__init__.py`, the `~` trap, and
  sharing one cache across worktrees.

## [0.1.0] - 2026-12-02

First versioned release of the bundle as it stood after the agent-transcript
mining of 2026-12-01 and 2026-12-02.

- `SKILL.md`: a description that triggers on running Pants, reading its output,
  and editing BUILD files, `pants.toml`, resolves, and lockfiles; first moves,
  running Pants from an agent (exit codes, detached long runs, the pantsd lock,
  sandboxes without write access), BUILD and backend rules, debugging and
  caches, parallel workspaces.
- References: core workflow, Python, Docker and shell, running Pants from
  agents, troubleshooting (including leaked resolve staging and safe
  `pex3 cache prune`), parallel workspaces, upstream sources, reporting
  friction.
- Scripts: `pants_repo_probe.py` (stops after a read-only or timeout failure),
  `pants_cache_maintenance.py` (pex layout check with `--pex3`, leaked staging
  report).
- Apache-2.0 license, also shipped in the bundle as `LICENSE.txt`.
