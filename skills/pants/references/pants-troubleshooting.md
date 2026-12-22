# Pants Troubleshooting

## First Diagnosis

Prefer targeted diagnosis before cache deletion or global changes:

```bash
pants --print-stacktrace -ldebug <goal> <spec>
pants --keep-sandboxes=on_failure <goal> <spec>
pants --no-pantsd <goal> <spec>
```

Use `--keep-sandboxes=always` only when repeated sandbox inspection is needed.

## Import Errors

Check in this order:

1. source root from `pants roots`,
2. owner target with `pants list path/to/file.py`,
3. direct and transitive dependencies,
4. requirement target and lockfile membership,
5. import-name to distribution-name mapping,
6. resolve compatibility between first-party and third-party targets.

Avoid adding `# pants: no-infer-dep` or `!address` before understanding the
actual ownership or resolve problem.

## Missing Files And Resources

If a command works outside Pants but fails in Pants, inspect the sandbox. Missing
files usually need a `resource`, `file`, generated target, or explicit
dependency. Also check `.gitignore`, `pants_ignore`, and generated-output paths.
When generated code is expected on disk, verify whether Pants only materializes
it inside the sandbox; use `pants export-codegen` only when external inspection
is needed.

## Target Ownership Ambiguity

Multiple owners often come from overlapping `sources` globs or too many manual
targets. Prefer simplifying the BUILD metadata and using target generators over
patching around ambiguity.

## Sandbox Workflow

After a sandbox failure:

1. copy the sandbox path from the log,
2. list its files,
3. inspect `__run.sh` if present,
4. compare expected runtime inputs with declared target dependencies,
5. rerun the smallest failing spec after the metadata fix.

## pantsd And Cache

Treat invalidation debugging and size-based cleanup as separate workflows.

For suspected invalidation issues:

```bash
pants --no-pantsd <goal> <spec>
pants --no-local-cache <goal> <spec>
```

If `--no-pantsd` resolves the issue, restart the daemon by removing
`.pants.d/pids/` from the build root. Preserve `.pants.d/workdir/pantsd/` logs
and persistent cache contents when they may be useful for an upstream bug
report. Delete global cache directories only after targeted diagnosis and with
a clear explanation of cost.

For size-based cleanup, measure first:

```bash
python <skill-dir>/scripts/pants_cache_maintenance.py --pretty
python <skill-dir>/scripts/pants_cache_maintenance.py --limit launcher=512 --limit named_caches=1024 --apply
```

The helper is read-only unless `--apply` is provided, and it only deletes cache
categories with explicit `--limit NAME=MB` values that are exceeded.
`shadowed_caches` and `pex_roots` are reported for information; neither is a
deletion target in its own right. One caveat: a pex root nested inside a cache
category -- `<named_caches_dir>/pex_root`, or a `PEX_ROOT` pointed inside it --
is removed along with its parent when that category's limit is exceeded. Such an
entry is reported with `inside_named_caches: true` and a note saying so.

`--apply` is refused, with the reason in `warnings`, when a cache path contains
the build root, the home directory, or another cache, and when the helper cannot
resolve the paths (`config_trusted: false`): an `@file` value, `%(user)s` or
`%(pants_workdir)s` in a cache path, a value Pants rejects, or a
`.pants.bootstrap` or `.env` that names a cache variable, since only the launcher
loads those. In the second case take the option values from
`pants --no-pantsd help-advanced global`. The paths are for a run from the build
root; command-line flags and scripts sourced by `.pants.bootstrap` are not seen.

## Why A Python Test Reran

A successful test result is reused only when the whole process matches: input
files, arguments, environment, timeout, and platform. Beyond the sources, these
change the key of a Pytest run (checked on Pants 2.32):

- **`PATH` of the caller.** `[pex].executable_search_paths` defaults to
  `["<PATH>"]`, and Pants writes the expanded value into the script that starts
  Pytest. Any other list, even with one more empty directory, is a miss, so terminals
  and agents with their own shim directories do not share results. Fixed
  directories such as `["/usr/local/bin", "/usr/bin", "/bin"]` avoid that. The
  cost: this is the `PATH` of nearly every Pex process, so tests, sdist builds, and
  Python tools stop finding compilers or `git` installed elsewhere.
  List every directory the repo needs and propose it as a repo-wide change.
- **The interpreter's absolute path**, written into the same script. It is found
  through `[python-bootstrap].search_path`, which includes `<PATH>` by default
  and is not affected by the option above.
- **Passed-through variables**: `[subprocess-environment].env_vars` (by default
  the locale and `SSL_CERT_*`) and `extra_env_vars`, both the `[test]` option and
  the target field.
- **Coverage.** `--test-use-coverage` adds `--cov` arguments, so runs with and
  without coverage never share results.

To find the difference, keep the sandbox of both runs and compare them.
`--force` is needed because a cached result creates no sandbox. Each path is in
the log line `Preserving local process execution dir <path> for Run Pytest for
<test>`:

```bash
pants --keep-sandboxes=always test --force <test>    # once in each environment
A=<sandbox-1>; B=<sandbox-2>
diff -rq -x .cache -x __pycache__ "$A" "$B"
for d in "$A" "$B"; do    # PATH, interpreter, option names
  grep -oE '(^| )PATH=[^ ]*|^execute_pex_args=.*' "$d/pytest_runner.pex_pex_shim.sh"
  grep -oE -- "[ ']--[a-z][a-z-]*" "$d/__run.sh"
done
```

Do not print or diff the two scripts whole: they hold the values of passed-through
variables, possibly secrets. When the lines above match, check whether those
variables differ between the two environments, again without printing them.
`__run.sh` and test outputs such as the JUnit XML always differ. A different
timeout or platform does not show there at all.

Many tests rerunning after one unrelated edit usually means a broad dependency.
Pants infers a dependency on every non-empty ancestor `__init__.py`
(`[python-infer].init_files`), and for tests on every ancestor `conftest.py`, when a
target of the same resolve owns the file. So
assets or docs listed in the `dependencies` of the package root's target reach
every test below it:

```bash
pants dependencies --transitive <test>
pants dependents --transitive <asset-target>
```

Moving the asset off the root target helps only the tests that do not also
depend on it some other way, such as declaring the same bundle themselves. Count
the dependent tests before and after.

## Resolve Cache Paths From Effective Config

`pants.toml` is not authoritative on its own. Pants reads `pantsrc_files`
(`/etc/pantsrc`, `~/.pants.rc`, `.pants.rc` by default) after it, then `PANTS_*`
environment variables. Confirm the live location before measuring or deleting:

```bash
pants --no-pantsd help-advanced global
```

Each overridden option prints `current value: <path> (<source>)`.

When a cache option is redirected this way, Pants stops using the directory
named in `pants.toml` but never removes it. The old location stays on disk at
full size and reads as if it were the live cache. A repo-relative default such
as `.pants.d/lmdb_store` also leaves one copy per git worktree. The helper
lists these under `shadowed_caches` with size and newest mtime (meaningful only
when `config_trusted` is true); verify against
`help-advanced global` before deleting one.

When clearing a shadowed repo-local cache, delete only the redirected cache
subdirectories. `pants_workdir` (`.pants.d/workdir`) and `.pants.d/pids` stay
per-build-root whatever the cache options say, and they are live state.

## Cache Size Limits Do Not Cover Everything

`local_store_*_max_size_bytes` bound `local_store_dir`, and Pants garbage-
collects it to one tenth of their sum. Nothing bounds `named_caches_dir`. Its
`pex_root` subtree grows without limit as resolves change, which makes it the
usual source of unexplained growth once the local store is capped.

## Leaked Resolve Staging

Pex resolves into `<pex_root>/downloads/<n>/.tmp/resolver_download.*` and
removes that directory when the resolve finishes. A run that ends abruptly while
a resolve is staged (killed by a timeout wrapper or a cancelled agent command)
leaves it behind, and nothing ever collects it: no size option bounds it and
`pex3 cache prune` does not touch it. Under agents this can reach tens of
gigabytes of duplicated wheels. The cache helper reports such directories per
pex root as `leaked_resolver_staging`; a live resolve owns one too, so remove
them only while no Pants or pex process is running.

## Pruning PEX Caches

Do not prune a pex root with `find -mtime`. Wheels are installed once and
hardlinked into every venv that uses them, so an old mtime does not mean an
entry is unreferenced, and archive extraction can leave files dated decades in
the future. Use the reference-aware pruner, `pex3 cache prune`, which keeps its
own last-access markers, but only with a `pex3` that reads the cache's layout.

Pex shards each cache kind by layout version (`unzipped_pexes/<v>`,
`venvs/<v>`, `installed_wheels/<v>`, ...) and bumps a kind's `<v>` between
some releases, while `bootstraps/0` and `user_code/0` never change. A `pex3`
enumerates only the root entries (`unzipped_pexes`, `venvs`) of its own
layout. When some of the cache's root entries sit in other shards, it can treat
the dependencies they share with its own layout as unused and delete them,
whatever `--older-than` says: the bootstraps and user code, and the installed
wheels too when both use the same `installed_wheels` shard. On a Pants-managed
root every Pants goal then fails with `ModuleNotFoundError: No module named
'pex'`. The dry run lists those entries as ordinary unused dependencies, so it
does not flag the problem. Check the layout with the exact command you will
prune with:

```bash
pants --no-pantsd help-advanced pex-cli    # the `version` Pants runs, e.g. v2.95.1
PEX3=(uvx --from 'pex[management]==2.95.1' pex3)    # bash array: one command, used for every step
python <skill-dir>/scripts/pants_cache_maintenance.py --pretty --pex3 "$(printf '%q ' "${PEX3[@]}")"
```

Stop here unless the helper reports `"prune_safe": true` for the root you mean
to prune. `shared_shards` names stores that are symlinks out of the root,
which other roots' entries may use; such a root is never safe.

Then preview with that same command, review the list, and only then prune:

```bash
"${PEX3[@]}" cache prune --older-than "60 days" -n --pex-root <root>
```

```bash
"${PEX3[@]}" cache prune --older-than "60 days" --pex-root <root>
```

`unreached_shards` lists shards that pex3 leaves alone, which that prune will
not reclaim. A root that also holds a populated root-entry shard of an older
layout, such as `venvs/1` next to `venvs/3`, stays unsafe for every single
`pex3`. Those shards hold derived entries (extracted PEXes and venvs): with no
Pants or pex process running you may remove the old shard directory whole and
rerun the check, and anything that still uses that layout rebuilds its entries
on its next run. Virtualenvs exported with Pants'
`symlinked_immutable_virtualenv` mode link into these venvs, so re-run
`pants export` for such resolves afterwards. Otherwise skip that root.

If a prune already broke the cache, remove `<root>/unzipped_pexes` and
`<root>/venvs`, both derived; the next Pants run rebuilds them and the
bootstrap, downloading wheels again if the prune removed them.

The `-n` preview is not fully read-only in every pex version: pex 2.95.1, for
example, still runs `pip cache remove` for unused wheels when no PEX entry is
old enough to prune. Prune each root separately: the
Pants-managed one at `<named_caches_dir>/pex_root`, and any user-level
`PEX_ROOT` (current pex defaults to the platform cache directory; older
versions used `~/.pex`). Never prune while a Pants command is running, and note
that pex takes a cache write lock that blocks until every other pex process
exits -- a long-running `pants run ...:server` will stall the prune, so stop it
or skip that root.

The totals `pex3 cache prune` reports are apparent sizes, not reclaimed disk.
Most of a pex root is `installed_wheels`, and a venv's content is hardlinked to
it, so pruning venvs frees far less than the printed figure. Measure the root
with `du -sh` before and after to learn the real number; a run reporting 16.6 GB
pruned can return roughly 2 GB.

Two failure modes worth planning for:

- Entries written by an older pex version can lack the `.last-access` marker,
  and the prune aborts on the first one with `No such file or directory:
  .../.last-access`. Widen the cutoff, or recreate the missing markers with
  `touch -r <entry-dir> <entry-dir>/.last-access` so the recorded access time
  matches the directory rather than now. Never fall back to manual deletion.
- Automate the prune non-fatally. One bad entry must not take down a scheduled
  sweep.

## Cache Directory Map

- Launcher cache: `$HOME/.cache/nce` on Linux or
  `$HOME/Library/Caches/nce` on macOS. Cache it against the Pants version.
- `named_caches_dir`: defaults to `$HOME/.cache/pants/named_caches`; tools such
  as PEX store reusable tool data here. Cache it against tool inputs such as
  Python lockfiles.
- `local_store_dir`: defaults to `$HOME/.cache/pants/lmdb_store`; this stores
  local process results. In CI, preserve it only when the invalidation key is
  broad enough, or prefer remote caching for fine-grained reuse. CI and
  developer machines can share remote results of Python tests only when
  everything in "Why A Python Test Reran" matches, above all the `PATH` value and
  interpreter path, not just the OS and Python version (derived from the key, not
  measured).
- A non-empty `XDG_CACHE_HOME` replaces `$HOME/.cache` in the last two on every OS
  (macOS included, where neither is under `Library/Caches`). On Linux an absolute
  one also moves the launcher cache, unless `SCIE_BASE` sets that.
- `pants_workdir`: defaults to `.pants.d/workdir` under the build root. It holds
  logs and temporary workdir state and is not the persistent cache.
- `pants_distdir`: defaults to `dist/`. It holds package artifacts and is not a
  cache.

For `named_caches_dir` and `local_store_dir`, absolute paths are used directly;
relative paths are relative to the build root. The exception, seen on Pants
2.32: with `--no-pantsd` from a subdirectory they resolve against that
subdirectory, which leaves a stray cache there. In multi-repo work, global cache
cleanup can disturb other active Pants projects.

Pants does not expand `~` or `$VAR` in these options. `local_store_dir =
"~/.cache/x"` creates a directory literally named `~` in the build root, one per
worktree, and nothing is shared. In a config file write `%(homedir)s/.cache/x`;
in a `PANTS_*` variable, where `%(...)s` is not substituted either, use an
absolute path. A configured `pantsrc_files` has the same trap since Pants 2.25:
a `~/...` entry is silently ignored, although the built-in default
`~/.pants.rc` works. The cache helper reports the stray directory as
`literal_tilde_dir`. Fix the option first. Then, with no Pants running in that
build root, check that the directory holds only Pants caches, and if the user
agrees remove it by its absolute path. Never pass a bare `~` to `rm`: the shell
turns it into the home directory.

When measuring a pex root, count each inode once. Summing file sizes without
deduplicating hardlinks overstates it several-fold and makes size-based limits
fire on bytes that are not there. `du` and the bundled helper both deduplicate;
a plain file-size walk does not.

## Parallelism And Shared Resources

For tests that share ports, databases, GPUs, or external services, prefer the
repo's established mechanism such as `execution_slot_var` or a targeted
parallelism option. As a last resort for a specific run:

```bash
pants --process-execution-local-parallelism=1 test <spec>
```

Do not globally reduce parallelism without evidence.
