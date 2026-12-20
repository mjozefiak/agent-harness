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
Usage, budgeting, account management and lifecycle commands are provided by W3 and W4.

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
