# Running Pants From An Agent

How an agent should start Pants commands and read their results. These rules
come from agent sessions where the Pants command itself was fine but the
evidence drawn from it was wrong, or the run was killed and left debris.

## Read The Exit Code Pants Returned

Pants output is long, so agents trim it with `| tail`, `| head`, or `| grep`.
A pipeline's exit status is that of its last command, so
`pants test <spec> | tail -20` reports success when tests fail, and a `grep`
that matches nothing reports failure when they pass. Record the exit code of
the Pants process itself, then read the log:

```bash
rc=0; pants test <spec> > <log> 2>&1 || rc=$?
echo "pants exit=$rc" >> <log>
tail -40 <log>
exit "$rc"    # in a script or detached job, so whatever waits on it sees the Pants result
```

The `|| rc=$?` keeps the code even when the shell runs with `set -e`. Without
`set -e`, a pipeline's `${PIPESTATUS[0]}` read immediately after it also works;
under `set -e -o pipefail` the shell exits on the failed pipeline before that
line runs, so use the log recipe there. `set -o pipefail` alone is not enough:
it reports the last failing stage, so a passing run followed by a `grep` that
matches nothing still fails. Never take the
verdict from the shell's last command or from a "command finished"
notification; both describe the wrapper, not the goal. Use a log path unique to
the session, since other sessions may run Pants at the same time.

`pants test` prints the output of failed tests only by default
(`[test].output = "failed"`); use `--test-output=all` when passing tests must
show their output, rather than rerunning with ad hoc `pytest`.

## Long Runs: Detach, Do Not Kill

Broad specs such as `::` and first runs after a lockfile change can outlast an
agent's command time limit. Start them detached with output to a log, note the
process id, and wait for that process to exit; then read the recorded exit code.
Do not wrap Pants in a `timeout` shorter than the run. A killed run throws away
its work, and one killed mid-resolve leaves pex resolve staging behind (see
`pants-troubleshooting.md`, "Leaked Resolve Staging").

Before rerunning something that looks stalled, check whether the earlier Pants
process is still alive. Adopting the running one is right; starting a second
one either waits on the first or doubles the load.

## One Invocation At A Time Per Build Root

With pantsd (the default), invocations in one build root are serialized. A
second one prints `Another pants invocation is running. Will wait up to 60.0
seconds for it to finish before giving up.` and gives up after
`[GLOBAL].pantsd_timeout_when_multiple_invocations` (60 s by default). That
message means an earlier command in this build root is still running, yours or
another session's; it is not a Pants failure. To wait for it rather than fail,
pass `--pantsd-timeout-when-multiple-invocations=<seconds>` (`-1` waits
without limit).

The message goes on to suggest pressing Ctrl-C and rerunning with
`PANTS_CONCURRENT=True`. That advice is for an interactive user.
`PANTS_CONCURRENT=True` (the `--concurrent` option) runs that invocation
without pantsd, so it does not wait. It pays the full startup cost and does not
reduce load: every concurrent run starts its own processes. Use it for a
deliberate short overlap, not to get past a lock held by a duplicate run, and
not where the repository says to serialize Pants commands.

Each build root, including each git worktree of one repository, gets its own
pantsd. A daemon has no idle timeout: it stays resident until it is stopped or
grows past `[GLOBAL].pantsd_max_memory_usage` (then it exits, and the next
invocation starts a new one), so many worktrees mean many idle daemons holding
memory.

## Read-Only Sandboxes

Pants cannot start in a sandbox that makes the home directory or the
repository read-only, or that leaves no writable temporary directory. It
writes to a temporary directory, to the launcher cache (`~/.cache/nce` on
Linux), to the named caches and local store, and to `.pants.d` in the build
root. Without them it fails at startup, typically with `OSError: [Errno 30]
Read-only file system` on a file in the launcher cache, or with
`FileNotFoundError: ... No usable temporary directory found in ['/tmp', ...]`
from a traceback through `pants_loader.py`, when neither the temporary
directories nor the working directory is writable. In such a sandbox, for example a read-only review run, do not retry Pants: run the repo probe with
`--files-only`, read `BUILD` files and `pants.toml` directly, and leave Pants
verification to a session that can write.

## Stay Inside Pants For Pants-Owned Code

Before running `pytest`, `mypy`, or a formatter directly, check that the path
is not owned by Pants (`pants roots`, `pants list <path>`). For Pants-owned
code the direct tool runs against the ambient interpreter, not the resolve, and
its result is not evidence about the Pants build. Repositories often mix
Pants-owned and plain subtrees, so decide per path.
