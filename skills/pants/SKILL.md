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

Run the bundled tracked-file-safe probe when orientation matters:

```bash
python <skill-dir>/scripts/pants_repo_probe.py --pretty
```

Use the script path from the loaded or installed skill bundle, not from the target Pants repository. The probe prints JSON and does not edit tracked project files, but its default `pants --version` and `pants roots` calls may create local cache or daemon state. Use `--files-only` when Pants commands should not run. If the repo requires serialized Pants work or another Pants command is active, wait, reuse the active run, or start with `--files-only`.

## Core Commands

- `pants help goals`, `pants help subsystems`, `pants help <goal-or-subsystem>`
- `pants roots`
- `pants list <spec>`
- `pants dependencies [--transitive] <target>`
- `pants dependents [--transitive] <target>`
- `pants filedeps <target>`
- `pants peek [--exclude-defaults] <target>`
- `pants paths --from=<target-a> --to=<target-b>`
- `pants tailor <spec>` and `pants update-build-files <spec>`
- `pants fmt|fix|lint|check|test|run|package <spec>`
- `pants export-codegen <spec>` when generated sources must be inspected outside Pants
- `pants generate-lockfiles --resolve=<resolve>`

## Running Pants From An Agent

- Take the verdict from the exit code Pants returned, not from a pipeline: `pants test <spec> | tail` reports the exit status of `tail`. Write the output to a log, record `$?`, then read the log.
- Run long goals detached with a log and wait for the process; do not kill them with a short `timeout`. A run killed mid-resolve leaves pex resolve staging behind.
- `Another pants invocation is running` means an earlier command in this build root, possibly another session's, is still running. Wait for it (`--pantsd-timeout-when-multiple-invocations=-1` queues instead of giving up after 60 s) or reuse it. The message's own advice, `PANTS_CONCURRENT=True`, is meant for interactive users: it skips pantsd for a deliberate overlap and does not make parallel runs cheap.
- Pants needs a writable temporary directory, caches, and `.pants.d`; in a sandbox without them (`Read-only file system`, `No usable temporary directory`) use the probe's `--files-only` and do not run Pants.

## BUILD, Backend, And Packaging Rules

Prefer target generators and backend-native targets such as `python_sources`, `python_tests`, `python_requirements`, `shell_sources`, `protobuf_sources`, `docker_image`, `pex_binary`, and `python_distribution`. Avoid overlapping `sources` globs. Add explicit dependencies for resources, files, Docker build context inputs, shell scripts, generated/IDL sources, packaged artifacts, runtime data, plugins, and non-import relationships that dependency inference cannot see. Use `!address` only to suppress a known false inferred dependency.

Do not treat an ambient virtualenv, ad hoc Docker invocation, checked-in generated code, or standalone shell command as the source of truth when Pants owns that workflow. Inspect enabled backends, local plugin/macro configuration, requirement generators, resolves, lockfiles, module mappings, Dockerfile dependencies, shell command tools, codegen/protobuf settings, interpreter constraints, and tool lockfiles. Regenerate the narrowest affected lockfile.

## Debugging

For difficult failures, add `--print-stacktrace -ldebug` and use `--keep-sandboxes=on_failure`. Inspect the sandbox contents and `__run.sh`. For daemon/cache suspicion, try `--no-pantsd` and `--no-local-cache` before deleting caches. Measure cache size before cleanup and prefer the bundled cache maintenance helper. Resolve cache locations from the effective config, not from `pants.toml` alone: `pantsrc_files` and `PANTS_*` environment variables override it, and `pants --no-pantsd help-advanced global` prints the live path and its source. A redirected cache leaves the old directory on disk at full size; treat it as a stale candidate, not as the live cache. Never run `pex3 cache prune` with a `pex3` that cannot read the cache's layout shards (typically a newer pex than Pants runs): it can delete the bootstraps every Pants goal needs. Check first with the helper's `--pex3` option. Do not remove global Pants caches unless explicitly requested.

## Parallel Workspaces

Treat every editor window, terminal, agent session, or workspace as a separate Pants project. Re-probe `cwd`, build root, runner, version, source roots, resolves, and target addresses. Do not update global Pants config or delete global caches unless explicitly requested. Use unique temp files and avoid cross-project assumptions. When a repo says Pants is heavyweight or lock-prone, serialize all Pants commands in that repo, including read-only discovery.

## References

- Read `references/pants-core-workflow.md` for build root discovery, target selection, introspection, and verification flow.
- Read `references/pants-python.md` for Python requirement targets, resolves, lockfiles, tool lockfiles, and pytest behavior.
- Read `references/pants-docker-shell.md` for Docker images, shell scripts, shell commands, linting, and package verification.
- Read `references/running-pants-from-agents.md` before long or broad runs, when a run looks stalled or waits on a lock, or when the environment may be read-only.
- Read `references/pants-troubleshooting.md` for import errors, sandbox failures, cache/pantsd diagnosis, cache cleanup (pex prune only with the helper's `--pex3` check), and parallelism issues.
- Read `references/parallel-pants-workspaces.md` when multiple Pants repos, workspaces, windows, or agent sessions are active.
- Read `references/sources.md` when you need current upstream documentation links.
- Read `references/reporting-friction.md` when an instruction or helper of this skill misled you or failed as written, or a general Pants symptom that cost real time is not covered here, before offering the user a report.
