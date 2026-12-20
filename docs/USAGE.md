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
optional ah-local.toml and accounts.json. Local TOML tables merge recursively
and arrays replace defaults. Account switches and dated confirmations in
accounts.json take precedence. For example, to disable Go by default in
ah-local.toml, use the following.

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
ah usage [--json] [--fresh]
ah budget check --profile PROFILE [--model MODEL] [--account ACCOUNT] [--batch] [--fresh] [--json] [--est WIN=PTS]
ah account NAME on|off|status [--json]
ah account go confirm-no-balance [--note TEXT]
ah account go unconfirm-no-balance
```

State commands initialize SQLite on first use. A name selects its active
attempt or the newest match if none is active. Names remain reserved while
reported attempts await a verdict.
Ledger commands only read the log. Omit --since for all starts or specify an
inclusive ISO date/time (UTC by default). SECONDS totals complete v2 pairs.

Usage commands read quota meters without consuming limits and cache healthy
readings in `$AH_STATE_DIR/usage-cache.json` (60 s TTL; `--fresh` bypasses).
Missing required windows (including Claude `week` or Go `month`), stale samples
(including cache older than the latest reservation release), or unconfirmed
billing guards fail closed. Account switches and confirmations
(`use_balance_confirmed_off` via `ah account go confirm-no-balance`) live in
`$AH_STATE_DIR/accounts.json` (locked via `accounts.json.lock`). `stage24` is an
alias for `anthropic-company`; enabling it requires a live OAuth reading with
`extra_usage.is_enabled == false`. Legacy `DISABLE-<account>*` files are treated
as off until explicitly toggled in `accounts.json` and are never removed or
renamed.

## Launch and worktrees

```sh
ah worktree new lintel feature/my-ticket [--base origin/main] [--run-id RUN_ID]
ah launch --profile routine --name preview --brief ./brief.md --cwd "$PWD" \
  --client claude --model haiku --effort low --dry-run
```

Worktrees go under the repository's configured base directory. A standalone
`worktree new` creates a run for the branch. Workers and QA require a registered
worktree. Launch associates the attempt with the worktree's owning run.

Use `--role` for a legacy role. The optional `--account`, `--client`, `--model` and
`--effort` flags constrain the configured routes. W3 supplies the default
budget estimates. To override them, give one `--est-points WINDOW=POINTS` per
required window, such as `--est-points 5h=1 --est-points week=0.2`.
Use `--batch` to identify a batch job for W3 peak policy.

Dry-run prints the interactive command after static validation. A live launch
checks ownership, quota and local concurrency, sets up client trust and returns
the attempt ID. The terminal address is available through `ah state show ID`.
When a run's result is uncertain, use the returned attempt ID to inspect
`hc ls --all --json --label "ah.attempt=ID"` before repeating the launch.

`bin/lintel-launch-compat` accepts the legacy launcher flags and applies the
configured W2 routing and budget policy.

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
