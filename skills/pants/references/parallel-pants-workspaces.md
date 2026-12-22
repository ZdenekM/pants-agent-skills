# Parallel Pants Workspaces

## Contract

Every editor window, terminal, agent session, or workspace is a separate Pants
context. Before each Pants command series, re-check:

- current working directory,
- nearest `pants.toml`,
- runner choice (`./pants` vs `pants`),
- Pants version,
- source roots,
- resolves and lockfiles,
- relevant repo instructions.

Do not carry target addresses, resolve names, source roots, or lockfile names
from one repository to another.

## Global State

Do not write global Pants config, shell startup files, or shared cache settings
unless the user explicitly asks. Read local `.pants.rc`, `.pants.bootstrap`, or
repo instructions as local policy only.

Avoid global cleanup commands while another Pants repo may be active. If cache
cleanup is needed, prefer repo-local `.pants.d` paths when the repo uses them.

## Sharing A Cache Across Worktrees

By default all build roots of a user already share `~/.cache/pants`. A repo that
sets `local_store_dir` or `named_caches_dir` to a relative path gives every
worktree its own cold cache instead. When the user asks to share it, override
both in their personal `~/.pants.rc`, which applies to all their Pants repos:

```toml
[GLOBAL]
local_store_dir = "%(homedir)s/.cache/pants/lmdb_store"
named_caches_dir = "%(homedir)s/.cache/pants/named_caches"
```

Do not write `~` there; Pants does not expand it (see the cache directory map in
`pants-troubleshooting.md`). Sharing is safe for results: local store entries are
keyed by a digest of their content or of the process, so a worktree with other
sources gets other entries. The cost is contention: each store shard allows one
writer at a time and pex takes locks in the named caches, so concurrent runs can
wait for each other. The old per-worktree directories stay on disk; find them
with the cache helper.

## Temp Files

Use unique temp files for generated specs or helper output. Safe patterns:

- repo-local ignored temp directories,
- `mktemp`,
- Python `tempfile`.

Avoid fixed shared names such as `/tmp/pants-specs.txt`.

## Concurrency

Some repos tolerate concurrent Pants work; others explicitly treat Pants as a
heavyweight or lock-prone resource. If a repo says to serialize Pants commands,
do that for read-only discovery as well as modifying or verification goals.
This includes `pants roots`, `pants list`, and bundled probes that invoke Pants.
If multiple heavy jobs are already running, prefer polling/reusing the active
run, focused specs, or waiting over starting duplicate broad checks.

## Reporting

Final summaries should include the build root, exact Pants commands run, and any
checks skipped with reasons. This is especially important when multiple Pants
repos or agent sessions are active at the same time.
