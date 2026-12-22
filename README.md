# pants-agent-skills

Reusable, runtime-neutral agent skill for working in Pants/Pantsbuild repositories.

The repository has two layers:

- `skills/pants/`: the installable skill bundle. Keep it small, portable, and free of local repository assumptions.
- repo-level docs, tests, and scripts: development support for maintaining and validating the skill.

## Agent Runtime Compatibility

The portable artifact is the `skills/pants/` directory:

- `SKILL.md` contains the trigger metadata and short operational workflow.
- `references/` contains longer Pants guidance loaded only when needed.
- `scripts/` contains deterministic helpers such as the tracked-file-safe repo probe.
- `agents/openai.yaml` is an optional OpenAI/Codex adapter. Other agents can ignore it.
- `VERSION` and `LICENSE.txt` identify the release and carry the license with every copy.

For an agent that does not implement this exact skill format, use
`skills/pants/SKILL.md` as the entrypoint instructions and copy the whole
`skills/pants/` directory with it.

See `docs/agent-runtime-compatibility.md` for the runtime-neutral contract.
OpenAI/Codex adapter maintenance links live in `docs/openai-adapter-sources.md`,
outside the portable skill reference set.

## Install

Install by copying `skills/pants/` into the skill directory expected by the
target agent runtime. Prefer an explicit target when adopting a new agent:

```bash
python scripts/install_skill.py --target-root /path/to/agent/skills --dry-run
python scripts/install_skill.py --target-root /path/to/agent/skills --backup
```

The generic default targets `$AGENT_SKILLS_DIR` when set, otherwise
`$HOME/.agents/skills`:

```bash
python scripts/install_skill.py --dry-run
```

Codex/OpenAI-style local discovery is available as a runtime profile, not as
the repository's default contract:

```bash
python scripts/install_skill.py --runtime codex --dry-run
python scripts/install_skill.py --runtime codex --backup
```

A `claude` profile targets `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills` the
same way.

Existing installations are not overwritten unless `--force` or `--backup` is
provided. `--backup` moves the old copy to `<skills root>-backups/`, outside the
directory the runtime scans, so the agent never loads two copies of the skill.

Installed copies go stale silently, and an agent reads whatever copy its runtime
has. `--check` compares an installed copy with the source, file by file and
through symlinks, also flags `<name>.backup.*` copies left inside the skills
root, changes nothing, and exits 1 with the differing paths (2 on an error):

```bash
python scripts/install_skill.py --runtime codex --check
python scripts/install_skill.py --target-root /path/to/agent/skills --check
```

## Validate

Run the local validation suite before relying on the skill:

```bash
python scripts/validate_skill.py
python -m unittest discover -s tests
python skills/pants/scripts/pants_repo_probe.py --help
python skills/pants/scripts/pants_cache_maintenance.py --help
python scripts/install_skill.py --dry-run
python scripts/install_skill.py --runtime codex --dry-run
```

`skills/pants/scripts/pants_repo_probe.py` is read-only for tracked project
files. It discovers the nearest `pants.toml`, selects `./pants` when an
executable wrapper exists, parses core configuration, and runs only lightweight
Pants commands unless `--files-only` is used. The default Pants invocations may
still create local cache or daemon state such as `.pants.d/`.

`skills/pants/scripts/pants_cache_maintenance.py` reports Pants cache directory
sizes by default. It only deletes cache directories when `--apply` and explicit
per-cache `--limit NAME=MB` controls are provided. It also reports a directory
literally named `~` in the build root (`literal_tilde_dir`). For each pex root it also
reports leaked resolve staging and the populated layout shards; with
`--pex3 COMMAND` it says whether that `pex3 cache prune` can see all of them
and owns its stores alone, not through a symlink shared with another root
(`prune_safe`). Its `cache info` is pointed at an empty temporary root; the
command you pass may itself download pex, for example through `uvx`.

## Reporting Friction

If the skill or one of its helpers misled an agent, a recipe in it failed, or it
missed a general Pants case, open an issue with the "Pants skill friction" form:
https://github.com/ZdenekM/pants-agent-skills/issues/new/choose. The tracker is
public: describe the problem in generic terms with a minimal synthetic example,
without private code, names, paths, or secrets. The installed skill tells agents
when to offer such a report and how to draft it
(`skills/pants/references/reporting-friction.md`); the user normally submits
it. The form tests in `tests/test_issue_form.py` need PyYAML and skip without it.

## Development Notes

When improving the skill from a real local repository, extract workflow rules,
not private code or project-specific policy. Put longer Pants detail in
`skills/pants/references/*.md`; keep `skills/pants/SKILL.md` focused on the
agent's first moves, decision points, and validation habits.

Use `docs/agent-field-notes.md` as the repo-local promotion queue for reusable
lessons before moving them into the installable skill bundle.

When validating an installed copy under a hidden directory such as
`.agents/skills/pants`, run targeted checks against the installed helper scripts
if the target repository's normal scanners skip dot-directories.

## Versions And Releases

`skills/pants/VERSION` holds the bundle's version (SemVer); `CHANGELOG.md`
lists what each version changed. To release: move the `Unreleased` entries
under a new `## [<version>] - <date>` heading, set `VERSION` to the same
value (`scripts/validate_skill.py` checks they agree), merge, then tag
`v<version>` and publish a GitHub release from the tag.

## License

Apache License 2.0; see `LICENSE`. A redistributed copy of the `skills/pants/`
bundle should carry the license with it.
