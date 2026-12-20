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

Run the suite with Python 3.11+ on PATH. Tests use temporary state directories.

```sh
python3 -m unittest discover -s tests
```

See [integration contracts](CONTRACTS.md) for APIs, policies and ownership.
