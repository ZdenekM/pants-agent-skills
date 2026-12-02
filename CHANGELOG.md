# Changelog

Versions of the installable `skills/pants/` bundle. The bundle's `VERSION`
file holds the current one; a release bumps it here and in `VERSION` together
and is tagged `v<version>`.

## [Unreleased]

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
