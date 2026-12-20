# Using ah

From the repository root on macOS or Linux, install a symlink.

```sh
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/bin/ah" "$HOME/.local/bin/ah"
export PATH="$HOME/.local/bin:$PATH"
ah config validate
```

The wrapper selects Python 3.11+ from /opt/homebrew/bin/python3 or PATH.
It preserves the caller's working directory. Only the standard library is needed.

AH_STATE_DIR defaults to ~/.lintel-agents. It holds state.db, ledger.jsonl and
an optional ah-local.toml. Local tables merge recursively and arrays replace
defaults. For example, use the following to disable Go locally.

```toml
[accounts.go]
enabled = false
```

Keep credentials out of configuration. The show command prints all settings.

```sh
ah config show [--json]
ah config validate
ah state init
ah state ls [--active]
ah state show ATTEMPT_ID_OR_NAME
ah ledger tail -n 10
ah ledger stats --since 2026-12-01
```

State commands initialize SQLite on first use. A repeated name selects the
newest attempt. Active includes reported attempts awaiting a verdict.
Ledger commands only read the log. Omit --since for all starts or specify an
inclusive ISO date/time (UTC by default). SECONDS totals complete v2 pairs.
Launch, worktree and account operations are covered by W2 and W3.

## Reports, cleanup and locks

```sh
ah done ATTEMPT_ID_OR_NAME --status completed --report ./report.md
ah wait RUN_ID --mode all --timeout 120
ah wait ATTEMPT_ID ah.attempt=OTHER_ATTEMPT_ID --mode any --timeout 30
ah reap
ah disk
ah notify send "QA" "Approval requested" --dedupe-key lin-42-qa --blocking
ah notify digest
ah notify retry
ah lock qa --repo lintel --timeout 0 -- ./run-qa
ah lock build --repo lintel -- swift build
```

`ah done` also accepts `blocked` and `failed`. Omit the attempt argument
inside a launched agent to use `AH_ATTEMPT_ID`. Reports go to the
parent address recorded at launch. An unavailable parent leaves a queued
notification. `ah wait` prints one JSON array with the current state of
every selected attempt. In `all` mode it returns when every attempt has
reported or reached a final SQLite state. A blocked terminal interrupts both
modes and includes a short screen excerpt when readable. Gemini's startup
authentication status has a 15-second grace period. A terminal error or
exit without a report also returns early for inspection. A timeout exits with
code 1.

`ah reap` and `ah disk` display plans. Add `--apply` to recheck and
execute eligible actions. Reap checks the worktree registry, local tracking
refs, and live terminal directories. It can verify a squash merge using
a merged PR into main at the same commit. A run marked `closed` also
qualifies for merge eligibility. After closing a terminal, rerun the plan to
see whether its former worktree is eligible. When needed, reap retains
submodule repositories in an archive under the Git common directory and
reports its path. Disk checks the volume containing the state directory and
stops reclaiming `.build/` caches once the volume reaches the configured
threshold.

`ah notify digest` lists undelivered entries from SQLite as JSON.
`ah notify retry` retries failed desktop deliveries and queued messages to
stored parent addresses. Ordinary notices and alerts over the daily cap stay
available in the digest. The build slots and QA lock share the legacy lock
files under `AH_STATE_DIR/locks`. Use `--dry-run` to inspect the lock and
screen status. QA checks the screen both before and after acquiring the lock
when the repository requires it.

Optional lifecycle overrides in `ah-local.toml`, with default values
shown below.

```toml
[policy]
disk_min_free_gb = 25
notify_blocking_per_day = 3
reported_terminal_grace_seconds = 86400
```

Run the suite with Python 3.11+ on PATH. Tests use temporary state directories.

```sh
python3 -m unittest discover -s tests
```

See [integration contracts](CONTRACTS.md) for APIs, policies and ownership.
