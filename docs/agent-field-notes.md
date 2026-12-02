# Agent Field Notes

Local knowledge base for reusable lessons from applying `pants-agent-skills` in
real repositories.

This file is development input for the skill. It is not installed with the
portable `skills/pants/` bundle; users of the installed skill report friction
through the repository's issue form instead, and accepted issues are promoted
here or straight into the bundle. Keep entries general enough to improve the
skill without leaking private repository names, paths, credentials, or
project-specific policy.

## How To Add Notes

Add newest entries at the top of `## Entries`. Keep each entry compact and
actionable:

- `Context`: anonymized repository shape and Pants version when relevant.
- `Observed`: concrete behavior seen by the agent.
- `Risk`: why the current skill can mislead agents or miss a quality issue.
- `Candidate skill change`: how to improve instructions, references, scripts,
  tests, or docs.
- `Status`: `open`, `promoted`, or `rejected`, with the target file when known.

Prefer rules that are reusable across repositories. If a lesson is specific to a
single repo, keep it in that repo's `AGENTS.md`, plans, or local memory instead.

## Entries

### 2026-12-02 - The Same Mining On A Second Machine

- Context: a development server running Pants 2.32 and 2.33 repositories, one
  month of transcripts: 674 Claude Code and 627 Codex files, scanned with the
  same deterministic regexes. 1,624 shell calls match the Pants command regex
  (some only mention `pants` in a heredoc or grep pattern); 1,009 of them, in
  94 sessions, run `pants` at a command position.
- Observed:
  - The skill was loaded in none of those 94 sessions. The Claude copy was
    installed; the Codex copy was missing, so no Codex session could load it.
  - 46 calls in 17 sessions piped Pants straight into `tail`, `head`, or
    `grep` without recording its exit code, printed a Pants failure marker
    (`✕`; 33 of them `pants test`), and reported success to the agent.
  - 18 of the 27 Codex sessions that ran Pants failed at startup with
    `FileNotFoundError: No usable temporary directory found`. Python raises it
    only when neither the temporary directories nor the working directory (the
    worktree) is writable: a read-only sandbox that fails one step before the
    launcher cache. The probe and the reference knew only
    `Read-only file system`.
  - No pantsd lock waits: the machine serializes heavy runs outside Pants.
- Risk: the guidance that would have caught the green-on-red results never
  reached the agents, and sandboxed agents could not recognise the second
  startup failure.
- Candidate skill change: a description that triggers on running Pants and
  reading its output instead of on repository traits; the temporary-directory
  symptom in the probe, SKILL.md, and `running-pants-from-agents.md`.
- Status: promoted to the files named above. Whether the new description
  raises the load rate is measured by the next mining run, not here. Out of
  skill scope: installing the Codex copy on that machine; until then the next
  run measures only the Claude side there.

### 2026-12-01 - How Agents Run Pants, Mined From Session Transcripts

- Context: one workstation, several Pants 2.28-2.32 repositories, about five
  months of Claude Code transcripts (522 sessions, about 8,300 Pants commands)
  and 88 Codex sessions, scanned with deterministic regexes.
- Observed:
  - The skill was loaded in 3 of the 522 Claude sessions that ran Pants, and
    read in 48 of the 88 Codex sessions. The Codex copy was months older than
    the repository; nothing reported it.
  - 2,641 Pants commands were piped into `tail`, `head`, or `grep`; 158 of them
    kept the Pants exit status (`pipefail` or `PIPESTATUS`).
  - 2,319 were wrapped in `timeout N`; 2 results show such a wrapper firing
    (exit 124), and 10 hit the agent's own command time limit. That killed
    runs leak pex `resolver_download.*` staging is known from an earlier disk
    incident on this machine (25 GB), not measured in these transcripts.
  - 7 read-only Codex review sessions failed at Pants startup with
    `Read-only file system` in the launcher cache.
  - `PANTS_CONCURRENT=True` appeared about 160 times, mostly to get past the
    pantsd lock.
  - A `pex3 cache prune` run with a newer pex than Pants vendors deleted every
    bootstrap and broke all Pants goals (`No module named 'pex'`). Verified
    on 2026-12-01: pex 2.95.1 (Pants 2.32) reads `unzipped_pexes/3` and
    `venvs/3`, pex 2.107.1 reads `/5`.
- Risk:
  - Agents report green on red runs, kill long runs and leak disk, retry Pants
    where it cannot start, and the skill's own prune recipe could reproduce the
    bootstrap loss.
- Candidate skill change: new `references/running-pants-from-agents.md` and a
  short SKILL.md section; pex layout check (`--pex3`) and leaked-staging report
  in the cache helper; read-only hint in the probe; `install_skill.py --check`
  and a `claude` runtime profile.
- Status: promoted to the files named above. The 3-in-522 load rate is a
  trigger problem the content cannot fix; the description was rewritten on
  2026-12-02 (entry above). Still open: a runtime hook that flags
  `pants ... | tail` and short `timeout` wrappers.

### 2026-06-02 - Run Dependency Import Checks Inside The Pants Resolve

- Context: Python API repository with Pants 2.32, one strict user resolve, no
  checked-in virtualenv, and direct Git/VCS runtime dependency pins.
- Observed:
  - A planned `python -c "import ..."` dependency smoke check failed under the
    ambient system Python because the Pants-managed resolve was not on
    `sys.path`.
  - The same import check passed when run through `pants repl <target>` with
    code fed on stdin, which built the target requirements PEX and activated
    the locked distributions without starting the service or touching hardware.
- Risk:
  - Agents may misclassify an ambient interpreter miss as a dependency upgrade
    regression, or may install packages into a local environment to make the
    check pass outside the repository's build contract.
- Candidate skill change:
  - For Pants-managed Python repos, run dependency import smoke checks inside a
    Pants-owned environment, for example `pants repl <python target>` with
    stdin, or another repo-approved Pants target, before treating an ambient
    `python -c` failure as evidence.
  - When a plan uses ambient Python for import checks, explicitly state whether
    that interpreter is expected to have the repo resolve installed.
- Status: promoted to `skills/pants/references/pants-python.md`.

### 2026-06-02 - Pants 2.32 Launcher And Strict Lockfile Upgrade Pattern

- Context: Small Python-only API repository upgraded from Pants 2.28.0 to
  2.32.0 using a repo-mandated `pants` executable from PATH, a single
  `python-default` resolve, CPython 3.12, and a Linux x86_64 development host.
- Observed:
  - The existing PATH launcher attempted to download a non-existent
    `pants.2.32.0-cp311-linux_x86_64.pex` artifact and failed before Pants
    could bootstrap.
  - Running `SCIE_BOOT=update pants` upgraded the launcher to `scie-pants
    0.13.2`; after that, `pants --version` successfully bootstrapped and
    reported Pants 2.32.0.
  - Regenerating the previous universal lockfile under Pants 2.32 failed while
    fingerprinting a macOS-only `pyobjc-framework-scriptingbridge` 12.2 sdist
    on Linux because the build script expected `/usr/bin/sw_vers`.
  - Setting `[python].resolves_to_lock_style = { "python-default" = "strict" }`
    produced a Linux/CPython 3.12 lockfile with locally vettable artifacts,
    removed macOS-only `pyobjc*` artifacts, and let `pants lint ::`, `pants
    check ::`, `pants test ::`, and `pants package //:server_dist` pass.
- Risk:
  - Agents may treat a Pants version bump as only a `pants.toml` edit and miss
    that newer Pants releases can require a newer `scie-pants` launcher.
  - Universal lockfiles can fail or include broad unvetted artifacts when a
    project only needs the current platform; resolving the error by pinning an
    unrelated transitive package hides the build-contract issue.
- Candidate skill change:
  - Add Pants-upgrade guidance: when a configured Pants version fails before
    bootstrap with a missing release artifact, inspect whether `scie-pants`
    needs `SCIE_BOOT=update pants`, and record the global launcher change.
  - In Python lockfile guidance, mention `resolves_to_lock_style` and prefer
    `strict` for single-platform repos when universal lockfiles pull irrelevant
    platform-only artifacts or fail while fingerprinting them.
  - After lockfile regeneration, inspect metadata fields such as `lock_style`,
    `platform_tag`, Pex version, and package drift, not only command success.
- Status: promoted to `skills/pants/references/pants-core-workflow.md` and
  `skills/pants/references/pants-python.md`.

### 2026-05-26 - First Test Slice Must Prove Target Ownership

- Context: Small Python-only Pants 2.28 repository that initially had no
  `tests/` tree and no `python_tests` targets.
- Observed:
  - A migration plan correctly added future `pants test tests::` checks, but the
    first slice creating tests did not explicitly require `tests/BUILD`,
    `python_tests()`, `pants tailor tests`, or `pants list tests::` before the
    test run.
  - In a no-wrapper repository, a Pants version bump in `pants.toml` also needed
    an explicit `pants --version` runner preflight to prove the PATH runner could
    bootstrap the configured version.
- Risk:
  - Agents can report a test plan that looks complete while the first test files
    are not owned by Pants, or while a PATH-based Pants runner is unable to run
    the updated configured Pants version.
- Candidate skill change:
  - In Python test guidance, say that the first test-adding slice should create
    or generate the `python_tests` target and verify it with `pants list
    tests::` before relying on `pants test tests::`.
  - In dependency/toolchain update guidance, include `pants --version` after a
    `pants.toml` version change when the repo has no executable wrapper.
- Status: promoted to `skills/pants/references/pants-python.md` and
  `skills/pants/references/pants-core-workflow.md`.

### 2026-05-26 - Do Not Parallelize Read-Only Pants Introspection

- Context: Small Python-only Pants 2.28 repository with source root `.`, one
  resolve, and a repo instruction to serialize Pants commands.
- Observed:
  - Running two read-only Pants introspection commands at the same time
    (`pants list ...` and `pants roots`) still triggered Pants' concurrency
    lock waiting message.
  - The command completed, but the evidence stream became noisier and confirmed
    that "read-only" does not mean "safe to run in parallel" for Pants.
- Risk:
  - Agents may parallelize harmless-looking Pants commands while gathering
    context, creating lock waits, confusing timing, or worse signal in final
    verification logs.
- Candidate skill change:
  - Add an explicit warning near the core commands/probe guidance: if a target
    repo says Pants is lock-prone or serialized, that applies to read-only
    discovery commands as well as fmt/lint/check/test/package.
  - In examples, avoid batching Pants commands through generic parallel tool
    wrappers even when each individual command is read-only.
- Status: promoted to `skills/pants/SKILL.md` and
  `skills/pants/references/parallel-pants-workspaces.md`.

### 2026-05-26 - Do Not Use PyPI Index Alone For Pants 2 Runner Selection

- Context: Python-only Pants 2.28 repository without an executable `./pants`
  wrapper, using `pants` from `PATH`.
- Observed:
  - `python -m pip index versions pantsbuild.pants` reported only the old 1.x
    package stream, while the configured and executable runner was Pants
    2.28.0.
  - `pants --version` and the repo probe gave the authoritative active runner
    version for the checkout.
- Risk:
  - Treating the `pantsbuild.pants` PyPI package index as the Pants 2 upgrade
    source can lead agents to record a false "latest" version or downgrade
    target.
- Candidate skill change:
  - For Pants version audits, prefer `pants --version`, `pants.toml`, and
    official Pants release guidance over `pip index pantsbuild.pants`.
  - If a plan explicitly asks for the pip-index audit, record the mismatch and
    keep the active Pants runner unchanged unless the repo has a separate
    approved upgrade path.
- Status: promoted to `skills/pants/references/pants-core-workflow.md`.

### 2026-05-26 - First Install In A Small Python-Only Pants Repo

- Context: Small Python-only Pants 2.28 repository with one user resolve,
  `lockfile.txt`, no executable `./pants` wrapper, and an installed repo-local
  copy of `skills/pants/`.
- Observed:
  - The probe correctly selected `pants` from `PATH`, found source root `.`, and
    reported the configured Python resolve.
  - The probe is read-only with respect to tracked project files, but its
    default mode runs `pants --version` and `pants roots`, which can create
    local Pants state, often ignored, such as `.pants.d/`.
  - `pants generate-lockfiles --resolve=<resolve>` in Pants 2.28 did not expose
    a no-update mode. Regenerating after one direct Git requirement revision
    also refreshed unrelated open transitive dependencies.
  - Installing the skill under a dot-directory such as `.agents/skills/pants`
    can make root-level quality tools skip the bundled Python helper script
    unless they are run against the hidden root explicitly.
  - Repositories without a local `./pants` wrapper need instructions that
    override the skill's default preference for `./pants` while still preserving
    per-repo runner discovery.
- Risk:
  - Saying that the probe "does not modify the repository" is too broad; agents
    may be surprised by local cache/daemon files even though tracked files are
    untouched.
  - A lockfile refresh can look like a narrow dependency sync while actually
    changing unrelated transitive versions. This is easy to miss if agents only
    check that Pants passes.
  - Quality evidence can be incomplete when helper Python lives under a hidden
    installed-skill directory and root scans ignore dot-directories.
- Candidate skill change:
  - Reword `SKILL.md`, `README.md`, and the probe docstring to say the probe is
    read-only for tracked/project source files, while Pants subcommands may
    create local cache or daemon state.
  - Replace the old `--skip-pants-commands` mode with a clearer `--files-only`
    flag, and mention when to use it.
  - Add reference guidance for lockfile updates: inspect `git diff --numstat`
    and named package/version diffs after `generate-lockfiles`; if unrelated
    transitive drift appears, either explicitly accept it or narrow the lockfile
    change using a repo-approved workflow.
  - Add a note that installed skill helper scripts may need targeted quality
    checks when the target repo's normal scanner ignores dot-directories.
  - Keep runner selection as discovery-first: prefer `./pants` when executable,
    but let target repo instructions require `pants` from `PATH`.
- Status: promoted by item:
  - probe tracked-file contract and `--files-only`: `README.md`,
    `skills/pants/SKILL.md`, and `skills/pants/scripts/pants_repo_probe.py`;
  - lockfile drift checks: `skills/pants/references/pants-python.md`;
  - hidden installed-skill validation: `README.md`;
  - runner discovery remains covered by `skills/pants/SKILL.md` and
    `skills/pants/references/pants-core-workflow.md`.
