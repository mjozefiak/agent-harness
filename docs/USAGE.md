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
```

State commands initialize SQLite on first use. A name selects its active
attempt or the newest match if none is active. Names remain reserved while
reported attempts await a verdict.
Ledger commands only read the log. Omit --since for all starts or specify an
inclusive ISO date/time (UTC by default). SECONDS totals complete v2 pairs.
The remaining commands are placeholders pending W2–W4.

Run the suite with Python 3.11+ on PATH. Tests use temporary state directories.

```sh
python3 -m unittest discover -s tests
```

See [integration contracts](CONTRACTS.md) for APIs, policies and ownership.
