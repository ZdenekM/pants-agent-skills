---
name: pants
description: Run, debug, and edit Pants/Pantsbuild. Use before any `pants` command or Pants goals (test, lint, check, fmt, run, package), when reading their output or exit status, when editing BUILD files, pants.toml, resolves, or lockfiles, and for dependency inference, source roots, hermetic sandboxes, pantsd locks, caches, Docker, shell, protobuf/codegen, plugins/macros, or parallel workspace sessions across build roots.
---

# Pants / Pantsbuild Workflow

Use this skill for the Pants build system. Always rediscover the active build root before applying Pants knowledge from another project.

## First Moves

1. Identify the active repository and Pants build root from the current `cwd`; do not reuse a prior window's runner, source roots, resolves, or target addresses.
2. Prefer an executable repo-local `./pants` wrapper. If none exists, use `pants` from `PATH`. Follow explicit repo instructions when they intentionally differ.
3. Inspect `pants.toml`, relevant `BUILD` files, repo instructions such as `AGENTS.md`, dependency inputs, lockfiles, and CI Pants workflows before changing Pants behavior.
4. Run `pants roots` before assuming `src`, `tests`, `research`, `/`, or any other source root.
5. Use narrow specs first: files, target addresses, directory specs, then changed specs. Use `::` for final verification or when the repo is small enough.

## Probe The Repo

Orient with the bundled probe, from the skill bundle rather than the target repo: `python <skill-dir>/scripts/pants_repo_probe.py --pretty`. It prints JSON and does not edit tracked files, but its `pants --version` and `pants roots` calls create local cache or daemon state. If another Pants command is active (in a repo that serializes Pants work, any command), wait for it, reuse it, or start with `--files-only`; use `--files-only` whenever Pants must not run.

## Core Commands

Introspection: `pants help <goal>`, `roots`, `list`, `dependencies`/`dependents [--transitive]`, `filedeps`, `peek`, `paths --from --to`. Changes and verification: `tailor`, `update-build-files`, `fmt|fix|lint|check|test|run|package <spec>`, `export-codegen`, `generate-lockfiles --resolve=<name>`.

## Running Pants From An Agent

- Take the verdict from the exit code Pants returned, not from a pipeline: `pants test <spec> | tail` reports the exit status of `tail`. Write the output to a log, record `$?`, then read the log.
- Run long goals detached with a log and wait for the process; do not kill them with a short `timeout`. A run killed mid-resolve leaves pex resolve staging behind.
- `Another pants invocation is running` means an earlier command in this build root, possibly another session's, is still running. Wait for it (`--pantsd-timeout-when-multiple-invocations=-1` queues instead of giving up after 60 s) or reuse it. The message's own advice, `PANTS_CONCURRENT=True`, is meant for interactive users: it skips pantsd for a deliberate overlap and does not make parallel runs cheap.
- Pants needs a writable temporary directory, caches, and `.pants.d`; in a sandbox without them (`Read-only file system`, `No usable temporary directory`) use the probe's `--files-only` and do not run Pants.

## BUILD, Backend, And Packaging Rules

Prefer target generators and backend-native targets over manual per-file targets, and avoid overlapping `sources` globs. Add explicit dependencies only for what inference cannot see (resources, files, Docker context, shell scripts, codegen, runtime data, plugins); use `!address` only to suppress a known false inferred dependency. When Pants owns a workflow, an ambient virtualenv, ad hoc Docker run, or checked-in generated code is not the source of truth. Regenerate the narrowest affected lockfile. Details: `references/pants-python.md`, `references/pants-docker-shell.md`, `references/pants-core-workflow.md` (configuration and backends).

## Debugging And Caches

For hard failures add `--print-stacktrace -ldebug` and `--keep-sandboxes=on_failure`, then inspect the sandbox and `__run.sh`. Suspect pantsd or caches: try `--no-pantsd` and `--no-local-cache` before deleting anything. Resolve cache paths from the effective config (`pants --no-pantsd help-advanced global`), not `pants.toml` alone, and measure with the bundled cache helper before cleanup. Never run `pex3 cache prune` without the helper's `--pex3` check: a pex3 that cannot read the cache layout can delete the bootstraps every Pants goal needs. Do not remove global caches or change global Pants config unless explicitly requested. Details: `references/pants-troubleshooting.md`.

## Parallel Workspaces

Treat every window, terminal, or agent session as its own Pants project: re-probe it, use unique temp files, and when a repo says Pants is heavyweight or lock-prone, serialize all Pants commands there, including read-only discovery. Details: `references/parallel-pants-workspaces.md`.

## References

- `references/pants-core-workflow.md`: build root discovery, target selection, introspection, verification flow.
- `references/pants-python.md`: requirement targets, resolves, lockfiles, tool lockfiles, pytest.
- `references/pants-docker-shell.md`: Docker images, shell scripts and commands, packaging.
- `references/running-pants-from-agents.md`: before long or broad runs, when a run stalls or waits on a lock, or the environment may be read-only.
- `references/pants-troubleshooting.md`: import errors, sandbox failures, why a test reran or missed the cache, pantsd and cache diagnosis, cache cleanup and pex prune.
- `references/parallel-pants-workspaces.md`: several Pants repos, workspaces, or agent sessions at once; sharing a cache across worktrees.
- `references/sources.md`: current upstream documentation links.
- `references/reporting-friction.md`: when an instruction or helper here misled you or failed, or a general Pants symptom that cost real time is not covered, before offering the user a report.
