# Block A integration contracts — Amendments 1 and 2 applied

W1 implements the shared APIs below. W2–W4 replace only their own stubs and
add their own tests. The signatures in those sections are the interfaces to
implement. No client, account or terminal discovery at import time.

## Conventions and CLI

Use Python 3.11 stdlib. All times on disk and in Meter are ISO 8601 UTC strings
with Z. Durations and timeouts are seconds. Quotas are percentage points of
one named window, in [0,100]. Paths crossing the SQLite or JSON boundary are
absolute strings. Never store credentials, command environments or prompts in
state, errors, logs or the ledger.

Each command module implements `register(subparsers: argparse._SubParsersAction) -> None`.
Use `parser = subparsers.add_parser("launch")`, add arguments and
`parser.set_defaults(func=handler)`. Remove the stub's pending flag.
`handler(args: argparse.Namespace) -> int` returns 0 for success, 1 for
operational failure or denial, 2 for usage errors. Emit diagnostics on stderr.
The CLI catches ValueError, OSError and sqlite3.Error. Translate subprocess
errors to a sanitized domain error derived from ValueError. Stubs return 2.
Python callers receive exceptions or the explicit negative results below.

## W1 shared interfaces

### Configuration

- `paths.ROOT`, `paths.CONFIG` are Path constants. `paths.state_dir()`,
  `paths.database()`, `paths.ledger()` return Path and honor AH_STATE_DIR at call time.
- `config.load(root: Path = paths.CONFIG) -> dict` reads providers, models,
  policy and repos/*.toml (keyed by stem), merges the owner's local overrides recursively
  (`paths.local_config()`, default `~/.config/agent-harness/local.toml`, `AH_CONFIG_DIR`
  overrides the directory; never read from a directory an agent may write) and applies optional `$AH_STATE_DIR/accounts.json` last, then validates.
  Arrays replace whole arrays. Strings retain ~ until use.
  `config.validate(cfg: dict) -> None` raises ConfigError(ValueError) on an
  invalid schema or reference. Missing required files raise OSError.
  `config.client_path(name: str, cfg: dict | None = None) -> str` is the one way `ah`
  finds `hc`, `agy`, the package reader’s `gh`, an agent client or `ah` through the absolute `[clients]` path (merged with
  local.toml, `~` expanded, same validation). Without `cfg` it reads only `[clients]`.
  A legacy `<state dir>/ah-local.toml` is copied once to the new place (0600, never over an
  existing file), kept as `ah-local.toml.migrated`, and the move is warned about on stderr; an
  earlier `.migrated` is never replaced: the next copy is `ah-local.toml.migrated.<UTC time>`
  (`%Y%m%dT%H%M%SZ`, with `-<n>` on a collision); when both exist the legacy file is ignored
  with a warning.
  Launch, wait, reap, disk, the agy meter and the adapters use it; none names a program literally.
  The optional `[commit.coauthors]` table maps a canonical model ID to a
  `Name <address>` trailer value.
- Top-level maps are accounts, models, aliases, policy, budget, profiles, roles,
  role_routes and repos. Account IDs select subscriptions, provider IDs
  select families (anthropic, go, codex, google). Client IDs select adapters.
  Account order for Anthropic is private then company, subject to enabled
  and explicit selection. Both Go clients share account go and its windows.
- `models.normalize(model: str, aliases: dict[str, str] | None = None) -> str`
  resolves one alias using the supplied map or the shipped defaults.
  `models.resolve(cfg: dict, model: str, effort: str | None = None) -> tuple[str, str | None]`
  uses merged aliases and splits registered Gemini effort suffixes. Providing
  both forms raises ValueError. Unknown historical IDs pass through.
  `models.routes(cfg: dict, role: str) -> list[dict]` accepts an old role or
  profile. It returns ordered copies with canonical model, optional effort
  and skip_peak. Unknown role raises KeyError. Resolve profile with
  `cfg["roles"].get(role, role)`. Keep the original role for anthropic_only.
  Model roles are allowed **profiles**. A role_routes entry replaces the
  profile list for that legacy role. Always recheck restrictions on overrides.
- A model's key is its ID. The first compatible client is preferred. Effort
  modes are flag, config, suffix_or_flag, none. A cost value is a number,
  a low/high range or "unknown". Units differ across providers. Fable's
  allowance is a sublimit. Unknown costs, message counts and dollar budgets
  cannot serve as point estimates. Peak hours are half-open UTC intervals,
  ISO weekdays 1–7. W3 alone handles Go peak deferral and multiplication.
  Never route dominated models. Escalation-only models
  require an explicit escalation. Review-extra supplements mandatory review.

#### Account overrides

W3 alone updates `accounts.json`. Hold an exclusive `flock` on
`accounts.json.lock` across read, merge, temporary file write in the same
directory and atomic `os.replace`. Preserve other entries. No component
writes TOML. W1 reads one snapshot without writing a lock file. W2 reads
account settings only through `config.load()`.

The JSON object maps canonical account IDs directly to overrides.

```json
{
  "anthropic-company": {"enabled": false},
  "go": {"enabled": true, "use_balance_confirmed_off": "2026-12-20T13:00:00Z"}
}
```

Only `enabled` (boolean) and dated confirmations (`use_balance_confirmed_off`
for Go, `fable_included_confirmed` for Anthropic) overlay the corresponding
`cfg["accounts"][id]` fields. Confirmations must come from JSON. W3 metadata
(`updated_at`, `verified_extra_usage_disabled`, confirmation notes ending in
`_note`) stays out of the config result. Invalid JSON, unknown accounts and
attempts to override billing rules raise ConfigError.

#### Policy and default estimates

In `[policy]`, paced windows (Claude `week`, Fable, Go `month`) follow a daily
allowance, not an elapsed-percentage rule: `(cap - used_at_day_start) / max(1,
days to reset)`, times `pace_burst = 1.5`. `used_at_day_start` is the first
reading of the local day (`pace_timezone = "Europe/Warsaw"`), stored in
`state.db` (`pace_snapshots`; a window that reset starts a new snapshot). Usage
since that snapshot, held reservations and the estimate must fit the allowance
and the cap. The snapshot keeps the **raw** reading (`used`) and, apart from it,
the points a stale Codex reading was widened by (`stale_margin`, set by
`pace.effective_meter` in `meta["raw_used"]`/`meta["stale_margin"]`). Today's spending
and the allowance use raw readings only; the margin narrows the cap check alone, so a
fresh rollout that drops it is never mistaken for a reset of the day. Both usage and
budget checks store the same snapshot, even if billing, routing or quota denies the start.
The pace is not applied when fewer than `pace_relax_hours = 12`
hours remain; the cap always applies; 5h windows have only the cap. A pace denial
returns `resume_at` (the next local midnight). `pace_margin` no longer exists.
Codex readings: `codex_stale_margin = 5` points per 24 h of reading age on the
week window. Owner confirmations expire after `confirmation_valid_days = 30`.
`peak_lookahead_minutes = 30` makes a peak that starts soon count already.
`[clients]` (providers.toml) gives each client's absolute path and
`agent_path` the fixed system part of the agents' `PATH`. `reports_root` is where the launcher
creates the default report directory. Other defaults are `disk_min_free_gb = 25`,
`notify_blocking_per_day = 3`, `review_rounds_max = 3` and
`retry_budget_per_ticket = 3`. Local TOML overrides using `max_review_rounds`
or `retries_per_ticket` map to the corresponding new names.

Each `[budget.default_reservation.<provider>]` table lists positive percentage
points for each window (calibration of 2026-12-20).

| Provider | 5h | week | month |
|---|---:|---:|---:|
| anthropic | 5 | 1 | — |
| codex | 10 | 2 | — |
| google | 15 | 4 | — |
| go | 5 | 2 | 1 |

Optional `[budget.model_reservation."<model>"]` tables hold points measured for one
canonical model. A table needs a known model, may cover only some of the provider's
windows, and takes finite numbers in (0, 100]; a non-table model entry is a
configuration error. Order of estimation per window: the built-in provider default,
then `[budget.default_reservation.<provider>]`, then `[budget.model_reservation."<model>"]`,
multiplied by the profile factor; ledger history replaces the result when it has
samples; an explicit `est_points` for that window wins over all of them.

`[budget.profile_factor]` maps profile names to positive factors. Omitted
profiles use 1.

### State

```python
state.init() -> None
state.now() -> str
state.create_run(task_id: str, repo: str, title: str = "") -> str
state.Reservation(window: str, points: float, capacity: float)
state.record_intent(*, task_id: str, repo: str, name: str, role: str, profile: str,
    provider: str, account: str, client: str, model: str, cwd: str,
    run_id: str | None = None, title: str = "", effort: str | None = None,
    parent_terminal: str | None = None, worktree: str | None = None,
    base_sha: str | None = None, brief: str | None = None,
    report_path: str | None = None, meter_before: dict | None = None,
    reservation: Iterable[state.Reservation] = ()) -> str
state.mark_launched(attempt_id: str, terminal: str) -> None
state.mark_status(attempt_id: str, status: str, *, outcome: str | None = None,
    report_path: str | None = None, review_rounds: int | None = None,
    meter_after: dict | None = None) -> None
state.find_attempt(identifier: str) -> dict | None
state.attempts(*, active: bool = False, run_id: str | None = None) -> list[dict]
state.active_attempts() -> list[dict]
state.reserve(attempt_id: str, request: state.Reservation) -> int
state.release(attempt_id: str) -> int
state.active_reservations(provider: str, account: str) -> list[dict]
state.transaction() -> ContextManager[sqlite3.Connection]
```

Create `state.db` and `ledger.jsonl` with mode 0600. All database connections
initialize/migrate automatically. A path has at most one worktree owner
with `removed IS NULL`. After removal the same run may reuse it with a new
row. Retain the old row. Use transaction() for short
SQL writes to worktrees, notifications, decisions and run status. It sets
foreign keys, WAL, busy_timeout, Row results and BEGIN IMMEDIATE. No nested
state calls, filesystem work, subprocesses or network inside it.

record_intent creates a run when needed and returns a new attempt ID. An
existing run must match task and repo. Persist the returned ID. Under the
same write lock, reject a name already active in any run with StateError.
Active means intent, launched, running or reported. Reuse after a final
status creates a new ID. find_attempt prefers an exact ID, then an active
attempt by name, then the newest matching history row. For mutations use
the resolved exact ID. Rows include all
attempt columns plus task_id, repo and title. Meter snapshots round-trip as
JSON dictionaries. The run owner manages runs.status separately.

Use mark_launched to attach the terminal to intent. Continue through running,
reported and accepted or rejected. A quick report can skip running, and an agent's
report is also accepted in `intent` (the launcher died before recording the
address). The recorded terminal address is the source of truth for the attempt's
terminal; the `ah.attempt` label only recovers the address of an `intent`. Failure
or abandonment can close any active stage. Repeating the same terminal is
a no-op. Repeating a status updates supplied metadata, preserving omitted
fields and t_end. A report ends agent work (t_end) and stays
active for adjudication. Reports and final states release all held windows
atomically. Final statuses cannot transition. Use outcome for finer distinctions
such as escalated. StateError(ValueError) signals invalid transitions, IDs
or run conflicts. SQLite errors propagate, including duplicate held windows.

Reservation points must be positive. Capacity is the smaller of window headroom
and remaining daily allowance where applicable, **before** pending holds.
For a 5h cap of 85 and usage of 70 pass capacity 15.
An existing hold of 9 allows at most 6 more. record_intent checks every window
against current holds for the same provider/account/window under one write
lock. CapacityError(StateError) rolls back the full operation, including any
new run. Standalone reserve returns a row ID. release returns the number of
holds released for the attempt and is idempotent.

### Ledger

```python
ledger.append(ev: str, *, attempt_id: str, run_id: str, task_id: str, **fields) -> None
ledger.read() -> Iterator[dict]
ledger.stats(since: str | None = None, *, by_effort: bool = False) -> list[dict]
```

Send start after launch, end at report/failure, outcome at adjudication.
Each event includes all three IDs. W1 supplies v=2 and t (override with
the actual event time during recovery). Missing IDs, unknown event kinds,
missing status on end and missing outcome on an outcome event raise ValueError. OSError indicates
uncertain persistence. JSON fields by producer follow.

| Event | Producer fields |
|---|---|
| start | name, role, profile, provider, account, client, model, effort, terminal, harness, cli_version, meter_before |
| end | status, outcome when known, report_path, meter_after, review_rounds, optional tokens_total |
| outcome | outcome (accepted/rejected/failed/abandoned/escalated), review_rounds |

Read tolerates legacy starts and damaged lines. Stats filter by start time,
join v2 by all IDs, take the first event of each kind and count every v1
line separately. For failed, abandoned or blocked, append fills a missing
end outcome from status. Stats count one result per attempt, preferring
adjudication over the end outcome, then falling back to those statuses for
older rows. A completed report alone implies no verdict.
Rows contain role, provider, model, starts, timed, seconds
(sum over complete pairs) and outcomes (counts). With by_effort they are also split by
effort ("?" when unknown). Bare aliases in v1 rows keep their pre-5.6 model. Reconcile missing events
from state. SQLite, hc and ledger are separate durability boundaries.

## W3 — usage, budget, account

Use dataclasses with these public fields. Serialize Meter with asdict for storage.

```python
Window(used_percent: float, resets_at: str | None)  # None only for an Anthropic 5h window that has not started (used 0)
Meter(windows: dict[str, Window], source: str, read_at: str, ok: bool, error: str | None,
      meta: dict[str, Any] = field(default_factory=dict))
Decision(allowed: bool, reason: str, reservation: tuple[state.Reservation, ...],
         meter_before: dict | None = None, resume_at: str | None = None)
usage.read_all(fresh: bool) -> dict[str, Meter]
budget.billing_guard(account: str) -> tuple[bool, str]
budget.check(account: str, model: str, profile: str,
             est_points: dict[str, float] | None = None, batch: bool = False) -> Decision
account.set_enabled(name: str, enabled: bool) -> None
```

- Key by account ID. fresh=True bypasses caches without starting agents. Exception: after HTTP 429 the account is
  not asked again for 5 minutes, also with fresh=True; the reading stays failed, so starts are denied,
  unless `[accounts.anthropic-private.last_good_meter]` lets `budget.check` use the last good reading (see USAGE.md).
  Report disabled or unreadable accounts as ok=False with a safe reason.
  Missing, stale, invalid or rate-limited readings block launch. Use 5h,
  week, month per account plus required_window for the selected model.
  Convert Gemini remaining fraction to used percentage. Keep read_at tied
  to the sample, including Codex rollouts. For each account, budget.check
  requires `read_at` (microsecond precision) strictly later than its last
  reservation release (`max(reservations.released)`). Otherwise fetch a fresh
  reading and deny if it still fails that test. After every reading the release
  is checked again; a release that landed during the read forces one more fresh
  reading, and a second change denies. Codex rollout readings have no maximum
  age, and the week window of a still-open reading gains the stale margin.
  **Fail closed on a reset.** When a Codex window has `read_at < resets_at <= now`
  (listed in `meta["stale_reset"]`), `budget.check` denies with a reason naming the
  window and the refresh command (`codex exec --skip-git-repo-check -s read-only
  -m gpt-6.2-sol "Reply with the single word: ok"`). It does not guess 0 %, move
  `resets_at` or count released work. Such a reading writes no `pace_snapshots` row
  for the reset window, in `budget.check` or in `pace.record_day_start` (`ah usage`);
  the first fresh reading sets the day's baseline. `ah usage` still shows the window,
  marked `stale: refresh`. A reading without a reset keeps the rule above: `read_at`
  must be later than the last release. The 120 s retry hint alone never waives
  freshness after release. Read the latest release and active holds together in one
  SQLite snapshot after estimation.
- Go peak handling lives in `budget.check`: a `skip_peak` route is skipped
  during the peak (the launcher goes to the next route), batch and routine work
  is deferred to the peak end, other work is charged at the multiplier once.
- billing_guard returns False on uncertainty. Require the configured evidence
  for each account. Absent useG1Credits in valid settings is acceptable,
  true is forbidden. Verify the environment too. Check explicit opencode
  model again at build time.
- Go's meter cannot show “Use balance”. The configured
  `requires_owner_confirmation = "use_balance_off"` requires the owner to
  run `ah account go confirm-no-balance`. W3 records the UTC timestamp in
  `accounts.json` as `go.use_balance_confirmed_off`. billing_guard denies Go
  unless both the confirmation and a monthly reading below 98% are present.
- Claude billing_guard reads the endpoint **without** `skip_spend=1`.
  Require `extra_usage.is_enabled == false`. Fable stays off for spec and
  sensitive, including overrides, until W3 verifies from `extra_usage` and
  `limits[]` that Fable cannot charge credits. A stored confirmation alone
  cannot enable it. Its 50% weekly allowance is a separate sublimit. Refuse
  Fable as an advisor until reservations cover the advisor's sublimit.
- W3 owns estimates. For `est_points=None`, multiply each provider default
  above by the profile factor. Explicit estimates supply unscaled per-window
  points. W2 passes only `batch` for peak handling. W3 checks the canonical
  model's UTC peak schedule in models.toml, defers Go batch work during a
  peak and applies the multiplier exactly once for other work in that peak.
  Every `Reservation.points` must be positive.
- For the canonical model, check calls billing_guard and verifies enabled
  status, live readings, projected pace and holds.
  Target 95%, Claude cap min(target, 100 − reserve) = 85% for 5h and week.
  Go refuses month usage or a projected total at or above 98%. Account for
  strict inequalities in the returned capacity. Denials return False,
  reason and (), with `resume_at` when the time is known (pace, peak, Codex
  grace). Success returns one Reservation per required window and
  the reading used. **The only write here is the day's `used_at_day_start`
  snapshot** (no attempts, no reservations). W2 passes the tuple unchanged to
  record_intent. On contention re-evaluate from a fresh reading.
- set_enabled accepts stage24 as an alias for anthropic-company. Before
  enabling it verify live extra_usage.is_enabled is false. Use the atomic
  accounts.json protocol above. Never rename legacy
  marker files. Raise ValueError on refusal or unknown account.

## W2 — adapters, launch, worktree

```python
Spec(model: str, effort: str | None, prompt: str, cwd: Path, sandbox: str | None,
     permission: str | None, account: str, name: str, advisor: str | None = None,
     add_dirs: tuple[Path, ...] = (), orchestrator: bool = False)
Command(argv: list[str], env: dict[str, str], cwd: Path, interactive: bool = True,
        unset_env: list[str] = field(default_factory=list))
adapters.get(client: str) -> Adapter
Adapter.build(spec: Spec) -> Command
launch.launch(role: str, name: str, brief: Path, cwd: Path, overrides: dict) -> str
worktree.new(repo: str, branch: str, base: str = "origin/main", *, run_id: str | None = None) -> Path
```

Adapters only build commands. Reject invalid client/model/effort/permission
combinations with ValueError. Use argv with individual arguments, no shell.
Run every agent interactively under hc, including reviewers.

| Client | Required form |
|---|---|
| claude | `claude --model MODEL [--effort LEVEL] "task"`, unset CLAUDE_CONFIG_DIR for private |
| claude-go | same executable with Go config dir and explicit non-Claude model, no effort or advisor |
| codex | `codex --no-daemon -m MODEL -c 'model_reasoning_effort="high"' -s SANDBOX -a never "task"` |
| agy | `agy --dangerously-skip-permissions --model MODEL [--effort LEVEL] -i "task"`, Gemini only, suffix XOR flag; research uses the same flag (read-only is a brief rule, not a sandbox) |
| opencode | `opencode mini -m opencode-go/MODEL --prompt "task"`, require configured route |

Gemini agents need `--dangerously-skip-permissions` because `accept-edits`
prompts for each shell command. Ignore transient `blocked (auth)` during
the first ~15 seconds of startup. Act only if the block persists.

`hc run` does not forward the caller's environment. W2 converts
`Command.unset_env` and `Command.env` to an argv prefix **after** `--` in
`hc run`, with each option, name and assignment passed as a separate argument.

```text
-- /usr/bin/env -u X -u Y K=V ... <program> ...
```

The order is fixed: every `-u NAME`, then every `K=V`, then the program (the
client's absolute path from `[clients]`). Always unset the credential variables
of the client (`GEMINI_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_*`, ...)
and `CLAUDE_CONFIG_DIR` for private Claude. Set `CLAUDE_CONFIG_DIR=<configured
directory>` explicitly for company and Go; an empty directory for those two
refuses the start. Build `PATH` from the directory of `clients.ah` (default
`bin/ah` in the running harness), repo `node_bin`, the directory of `clients.hc`,
other client directories and `policy.agent_path`. Set `GH_CONFIG_DIR` from the
repo. Include `AH_ATTEMPT_ID`, `AH_STATE_DIR` and the absolute `AH_BIN` for
reporting. Pass the same executable path in the launch prompt.

1. role accepts a profile or legacy name. Overrides may specify repo, task_id,
   run_id, parent_terminal, account, client, model, effort, sandbox, permission,
   est_points, advisor, add_dirs, escalation, batch. An advisor is available for Anthropic
   Claude. add_dirs is available for Codex. escalation requires an explicit model
   allowed for the profile. W2 passes the optional est_points and batch flag to W3;
   W3 owns default reservations and peak policy (skip_peak). W2 reads account
   switches only through config.load(). Reject unsupported overrides and bypasses.
   Resolve protected paths including symlinks and descendants, STOP, disabled
   accounts, role restrictions, ownership and existing live attempts before launch.
   Select ordered routes. Apply brief rules, trusted worktree setup and the
   environment allowlist, including AH_ATTEMPT_ID and AH_STATE_DIR for reporting.
   Research is read-only by brief rule only; reporting and `ah done` work in
   every mode. Codex gets `--add-dir` for the report directory and for
   `$AH_STATE_DIR/inbox/<attempt_id>/` **only**, never for the state directory, and
   `AH_SANDBOXED=1`; a writable directory (including `--cwd`, `--add-dir` and
   `--report-dir`) is refused when it overlaps, **in either direction** (neither ancestor nor
   descendant), the worktree of any other registered attempt or its Git directory, a protected
   checkout, `AH_STATE_DIR` as a whole (the only grants are the attempt's own `inbox/<id>`, which
   the launcher creates, and the subtree `<state dir>/reports`), `AH_CONFIG_DIR` or the checkout
   `ah` runs from; it may not be an ancestor of the attempt's own worktree or contain a configured
   `worktree_base`. The report directory is `--report-dir` (must exist) or
   `<policy.reports_root>/<YYYY-MM-DD>` (`reports_root` default `~/.lintel-agents/reports`, date in
   `pace_timezone`), created by the launcher; it is never derived from the brief's path. The check
   covers what a sandbox confines (Codex); other clients are not sandboxed by `ah`.
   The full path, date included, is built first and refused when any existing component from
   `reports_root` (itself included) or from `AH_STATE_DIR` down is a symbolic link (`lstat`); only then
   is it resolved (`realpath`) and tested in both directions. That one resolved path goes to argv
   and to the manifest. The `<state dir>/reports` exception holds only for a real directory, never
   a link. Directories are created component by component, never through a link.
   The launcher pre-generates the attempt ID, creates the inbox for Codex, and before the
   agent exists writes the **launch manifest** `$AH_STATE_DIR/private/attempts/<id>.json`
   (0600, one per attempt, never replaced: ids, repo, name, model, client, cwd, worktree,
   branch, Git directory, HEAD SHA at launch, checkout, report directory). A failure to
   write it or the inbox marks the attempt failed and starts nothing. `clients.*` must be
   regular files with X_OK (a directory is refused). `--model` takes an alias or a full ID;
   a refusal names the role and the allowed models. Claude research gets Bash and Write, Codex
   research is workspace-write, agy always skips prompts. Take appropriate
   build and QA locks. The launcher serializes validation and intent recording in
   the state directory. Active intents and launches hold writer slots per
   repository (`writer_slots`, separate from `build_slots`, which limits builds at the same time) and QA slots per configured lock name within that state directory.
2. Call W3 check with optional est_points and batch (default true for routine
   or a skip_peak route). On denial skip to the next route or raise
   LaunchError with reason; a ValueError from the check (e.g. an unreadable
   accounts.json) becomes `LaunchError("budget check refused: ...")`.
   Call record_intent with the base SHA, parent, canonical route, meter_before
   and reservation. On CapacityError do not start a terminal.
3. Run `hc run --bg --json --name NAME --cwd DIR --outlive-parent --label ah.attempt=ID -- /usr/bin/env ...`
   as a child of the orchestrator. Parse the terminal, call mark_launched,
   append start, return the attempt ID. Mark definite failures failed. If
   launch is uncertain or state/ledger fails after spawn, preserve the
   attempt and reconcile by label before any retry. Surface the attempt ID.
   Launch, wait and done serialize start recovery by attempt IDs. If a
   start event is missing, use the stored launch time or intent time and
   leave the unavailable CLI version null.
   The guarded trust-prompt fallback runs after the dispatch lock is released.
   `.claude.json` trust edits retry up to three times, comparing the file right
   before `os.replace`.
4. worktree.new uses the configured checkout and worktree directory, defaults
   to the origin/main ref, initializes recursive submodules when enabled,
   and records path, repo, branch, run_id and created
   in worktrees. Pass the owning run for launches. For a standalone call
   create a run for the branch. Reject path escapes and conflicting owners.
   Report failures with ValueError or OSError, retaining evidence for recovery.

## W4 — reporting, waiting, cleanup, notification

W4 implements this CLI. W2 includes it in `templates/brief-rules.md`.

```text
ah done [<attempt_id|name>] --status completed|blocked|failed --report <path>
```

Use `$AH_ATTEMPT_ID` when the positional argument is absent. Resolve the
identifier with find_attempt and pass the exact ID to report. Use the
submitted status in the ledger end event. Map it to state as follows.

| Submitted status | State status | Outcome at report |
|---|---|---|
| completed | reported | unset until adjudication |
| blocked | reported | blocked |
| failed | failed | failed |

```python
done.report(attempt_id: str, status: str, report_path: Path) -> None
done.adjudicate(attempt_id: str, outcome: str) -> None
# CLI: `ah verdict ATTEMPT_ID OUTCOME`. A launched agent is refused, except an l0 attempt grading one it started.
# Refused until the end event is in the ledger. Rounds are counted by `ah retry note`, not here.
wait.wait(target: list[str] | str, mode: Literal["any", "all"],
          timeout: float | None = None) -> list[dict]
reap.plan() -> list[dict]
reap.apply(plan: list[dict]) -> list[dict]
disk.plan() -> dict
disk.apply(plan: dict) -> dict
notify.send(kind: str, body: str, dedupe_key: str, blocking: bool) -> bool
```

- With `AH_SANDBOXED=1` (set by the launcher for Codex) `ah done` does not open `state.db`,
  call `hc` or read a meter: it validates the ID (`a_<16 hex>`, a name is refused), status and
  report file and writes `$AH_STATE_DIR/inbox/<id>/done.json` (v, attempt_id, status,
  report_path, t) atomically. `inbox.ingest()` (called first by `ah wait` on every poll,
  `ah reap` and `ah commit`) takes the `inbox` lock and, per `inbox/<id>/done.json`
  (regular file, ≤64 KiB): directory name = attempt ID = `done.json` attempt ID, status valid,
  attempt known, launch manifest present and consistent with the database row, report an
  existing regular file whose resolved path is under the manifest's `report_dir`; then it calls
  `done.report` (ledger, reservation release, parent `hc send` from the orchestrator). Accepted
  files become `done.ingested`; refused ones `done.rejected` with one warning on stderr (a
  second, different report for an ended attempt is refused this way); a database or disk
  error leaves the file for the next call.
- report validates the file and resolves the attempt through state. The CLI
  defaults to AH_ATTEMPT_ID when its positional argument is omitted. Map
  completed and blocked to reported, failed to failed, and abandoned
  (Python only) to abandoned. Capture meter_after when possible (one fresh reading, only for the attempt's account), mark_status,
  append end with the supplied report status, inform the stored parent and
  remove the terminal record if it has already finished. Persist notification
  failures for retry without redoing work. adjudicate records the final
  verdict and appends its outcome once. Invalid input raises ValueError.
- wait takes attempt IDs or `ah.attempt=ID` selectors, or one run ID string.
  Snapshot membership, read each attempt's terminal with `hc get ADDRESS --json`
  (labels, `status` object; `hc ls` has neither), recover an `intent`'s address
  from the label, follow one `hc events` stream per attempt (reopened when it
  ends), tolerate an hc restart until the timeout, and
  return all selected rows with SQLite status and hc_status when any/all
  attempts are reported or final. Return early for hc blocked (include a
  screen excerpt), or hc error or finished before a durable report. Treat
  Gemini's initial blocked/auth as startup for the first 15 seconds. Unknown
  or empty selection raises ValueError. Positive timeouts share one deadline
  across hc probes and screen reads. Zero requests one poll with at most
  one second for hc. Raise TimeoutError on expiry.
- **`ah reap --apply` and `ah disk --apply` are disabled** until Block B (`docs/FOLLOWUPS.md`):
  the CLI exits 2 with `reap apply disabled until Block B (see docs/FOLLOWUPS.md)` /
  `disk apply disabled ...` before reading or changing anything. The functions below stay and
  describe the intended behaviour; their tests are skipped for the same reason. Calling them from
  Python is refused too: `reap.apply`, `reap._remove`, `reap._to_trash`, `reap._purge`, `disk.apply`
  and `disk._remove` raise `reap.CleanupDisabled("... disabled until Block B (see docs/FOLLOWUPS.md)")`
  as their first statement, before any rename, move or delete.
- plan is read-only. Each item carries action, path, run_id, reason and safe.
  apply rechecks ownership, protected roots, containment, git cleanliness,
  pushed commits, merge and terminal liveness. Skip on uncertainty. Return
  each item with result applied/skipped/error and reason. Record removed
  after success. A closed run has `runs.status = 'closed'`. Every item reads `hc` anew, twice, after its slow lookups, the last read right
  before removal; no view is shared between items. A foreign
  terminal that vanished is not an error. Serialize final checks and removal
  with launch under dispatch.lock. Check nested and deinitialized repositories
  under the worktree's modules directory, including detached HEAD and all refs.
  Every Git call that names `HEAD` ends with `--` (a repository root has a `HEAD` file).
  Submodules must be clean and pushed (remote, no unpushed commits, no stash; reflogs count:
  `rev-list HEAD --all --reflog --not --remotes --`) or the worktree stays with a reason.
  **Cleanup never deletes a worktree.** `apply` moves the worktree and its Git directory
  (with `modules/`) to `<state dir>/trash/<UTC date>/<name>/{tree,gitdir,trash.json}`
  (rename, rolled back on failure; no `git worktree remove`, `deinit` or `prune`) and records
  `removed`. `trash.json` says how to restore (move both back, `git worktree repair`).
  Items of action `purge-trash` are the only deletion: trash folders dated at least
  `policy.trash_retention_days` (7) days ago. `ah reap` ingests the inbox first. A closed run has
  `runs.status = 'closed'`. disk uses the
  same ownership and liveness checks, accepts merged worktrees or closed runs,
  and removes only untracked `.build/` directories while free space is below
  policy. Its plan includes free_bytes, threshold_bytes and items by size.
- `ah commit [<attempt>] -m <msg> [--push]` (`commit.commit(attempt, message, *, push=False) -> dict`)
  is the trusted commit step for agents that cannot write `.git` (Codex `workspace-write`).
  It first ingests the inbox. The attempt must have reported or ended; no other attempt of
  the worktree may be in `intent`/`launched`/`running`. Ownership is proven from three sources
  that must agree: the database row, the launch manifest (run, repo, model, client, cwd,
  worktree, branch, checkout, Git directory) and Git (`<worktree>/.git` is a plain file
  `gitdir: <manifest gitdir>`, that directory lies in the configured checkout's `worktrees/` and
  its `gitdir` file points back at `<worktree>/.git`, `symbolic-ref HEAD` is
  `refs/heads/<manifest branch>`, the manifest's HEAD is an ancestor of HEAD). Everything runs
  under the cleanup lock and then the dispatch lock (the order `ah reap` uses), so no launch
  can start in the worktree meanwhile; every git command carries `-c core.hooksPath=/dev/null`:
  `git add -A`, `git commit --no-verify` (author from the repository's git config,
  `Co-Authored-By` from `commit.coauthors[model]` when present). With `--push` the token of
  `gh_config_dir` is required (none: refused before anything is committed), the SHA is pinned
  after the commit and pushed outside the dispatch lock as
  `git -c core.hooksPath=/dev/null -c push.followTags=false -c credential.helper= -c
  credential.helper='!gh auth git-credential' push --no-verify --no-follow-tags origin
  <sha>:refs/heads/<branch>` (no `+`), followed by `branch --set-upstream-to`. Nothing to commit
  is success (`committed: false`). The CLI warns about a missing trailer only for Anthropic
  models. Errors are ValueError.
- send persists one notification per dedupe_key. True means delivered now,
  False means duplicate or held for retry or digest. Only blocking desktop
  notifications interrupt, at most three per local day by default. Retain
  undelivered entries. `ah notify digest --ack` marks printed entries read;
  retries stop after 5 tries including desktop timeouts. Abandon missing
  parent addresses at once. Storage errors propagate. Never log secrets.

## B-pkg: receiving package (`ah/qa_package.py`, migration v7)

- `PackageSource` (Protocol): `block(key) -> list[Ticket]` (closed tickets of a Linear block) and
  `pull_request(repo, number) -> Ticket`. `Ticket(key, title, repo, sha, pr=None, body="", artifacts=None,
  preview_url=None)` uses a `config/repos` key, a 40-digit merge SHA, the untrusted PR description
  and an optional QA evidence directory. `Ticket.check` requires a Linear key and any preview URL
  must use HTTPS without user information. Card text neutralizes HTML, Markdown images and home paths.
- The CLI defaults to `qa_package.BridgeSource(cfg)`. It reads `tickets` through `state.readonly()`.
  A block has `is_block=1` and contributes direct children with `parent_id` equal to the block key
  and `state='accepted'`. A `--pr` request selects one row by `(repo, gh_pr)`. Outside SQLite, run
  `clients.gh auth token` with the repository’s `gh_config_dir` and pass the token only in the
  environment of `gh pr view N -R OWNER/NAME --json mergeCommit,body,headRefOid,state`.
  Both modes require `MERGED` and `mergeCommit.oid`. Planning fails with `PackageError(ValueError)`
  on absent links, unreadable PRs or missing merges. `StaticSource` backs `--source-file` for tests.
- `parse_request(block=None, pr=None) -> Request(kind, key)`; `plan(request, source, tools=None) -> dict`
  reads only; `build(request, source, tools=None, force=False) -> dict` returns
  `{"status": "ready", "path", "card", "reused"}` (plus `build_sha` on a new build) or
  `{"status": "deferred", "reason", "resume_when", "request"}`. `Tools` injects `run`, `hold`,
  `execute`, `screen`, `new_worktree` and `clock`. The plan verifies even one app commit with Git.
  `locks.hold` reserves a build slot before run creation and `worktree.new(..., run_id=...)`.
  The run closes in a finally block after compilation or failure. Worktree ownership remains
  registered for cleanup. The smoke process has `smoke_quit_after + 30` seconds under the QA lock.
  A process timeout fails the package. A lock timeout defers it. Failed folders retain only
  `FAILED.txt` and any `build.log` and `codesign.txt`. Reuse also clears a pending deferral.
- Deferral contract for the supervisor (B-sup): exit code `qa_package.EXIT_DEFERRED == 75`;
  `REASONS`/`RESUME` map a reason to its `resume_when` (`screen_unlocked`, `build_slot_free`,
  `qa_lock_free`); `deferred_requests()` lists open deferrals; re-running the same request replaces its
  row (at most one `deferred` row per request) and a success or failure removes it.
- `packages` table (v7, `CREATE ... IF NOT EXISTS`, independent of v5/v6): `id`, `request`
  (`block:LIN-124` | `pr:lintel#412`), `status` (`deferred|ready|failed`), `reason`, `fingerprint`
  (hash of the tickets' commits; the same fingerprint reuses a `ready` package), `build_sha`, `path`,
  `created`, `updated`, `detail`. v7 follows v5 (B-sup) and v6 (B-bridge) in `_MIGRATIONS`.
- Package folder: `$AH_STATE_DIR/packages/<label>-<UTC>[-n]/` (`label` is `LIN-124` or `pr-lintel-412`).
  `card.md` is rendered in one pass from `templates/test-card.md`; a placeholder the card does not
  provide is an error. `[pkg]` in `policy.toml` is validated by `config._pkg`.

## B-bridge — Linear <-> GitHub, queue, decisions, non-blocking questions (migration v6)

Migration v6 (`state._MIGRATIONS[5]`) is independent and idempotent (`IF NOT EXISTS`),
adding `tickets`, `ticket_dependencies`, `decision_records`, `ticket_questions`, and
`bridge_digest_runs`. Optional `[bridge]` config in `policy.toml` defines `linear_cli`,
`linear_team`, `default_repo`, `repo_labels`, and `digest_hours`.

```python
linear_bridge.linear_api(query: str, variables: dict | None = None, *, cfg=None) -> dict
linear_bridge.linear_comment_add(issue_id: str, body: str, *, reply_to: str | None = None, cfg=None) -> dict
linear_bridge.sync(apply: bool = False, *, repo: str | None = None, team: str | None = None, cfg=None) -> dict
state.readonly() -> contextmanager yielding a read-only sqlite3 connection, or None without a database
linear_bridge.get_ticket(ticket_id: str) -> dict | None
queue.rank(*, repo: str | None = None, now: str | None = None, include_blocks: bool = False) -> dict
queue.next_ticket(*, repo: str | None = None, now: str | None = None, include_blocks: bool = False) -> dict | None
decisions.record(ticket_id: str, text: str, spec_sha: str, *, worktree=None, qa_head=None,
                 question_id=None, reply_to=None, post_linear=True, repo=None, cfg=None) -> dict
decisions.record_qa_head(ticket_id: str, head: str) -> dict
decisions.update_spec(ticket_id: str, spec_sha: str, *, repo=None, cfg=None) -> dict
decisions.validate(ticket_id: str, *, spec_sha: str, head: str | None = None) -> dict
questions.ask(ticket_id: str, text: str, recommendation: str, *, blocking: bool = False,
              spec_sha=None, qa_head=None, dedupe_key=None, repo=None, cfg=None) -> dict
questions.digest(*, ack: bool = False, scheduled: bool = False, now_dt=None, cfg=None) -> dict
questions.answer(question_id: int, text: str, *, spec_sha=None, head=None, worktree=None,
                 reply_to=None, post_linear=True, cfg=None) -> dict
```

- `linear_api` inspects the JSON payload for top-level `errors` even when `linear api` exits 0
  and raises `BridgeError(ValueError)`. `linear_comment_add` passes `--reply-to` whenever
  replying to an existing comment.
- **The bridge makes no GitHub write at all** (owner decision of 2026-12-21: issues live in Linear,
  pull requests on GitHub). There is no `ah bridge push`, no `ah:linear` marker and no code that
  calls `gh`; GitHub issue/PR numbers come only from Linear attachments and from local rows. The
  only write to Linear is the decision comment of `decisions.post_comment` (`linear issue comment
  add`). `linear_api` reads issues. The package reader handles PR queries separately.
- `sync` **never writes to GitHub or Linear**. `sync(apply=False)` opens `state.db` through
  `state.readonly()` (no file created in the state directory, no migration; a missing database is
  an empty state; a database with a `-wal` but no `-shm`, e.g. a copy of an active one, is read from
  a private copy in a temporary directory that is removed afterwards) and returns the plan:
  `actions` (only `link_existing` and `update_state`, both local), `skipped` (ticket + reason) and
  `unlinked` (tickets with no GitHub issue). `sync(apply=True)`
  writes only local links, states and `ticket_dependencies`, re-deriving state inside its
  `BEGIN IMMEDIATE` transaction. States: `idea`, `spec_waiting`, `spec_approved`, `in_progress`,
  `build_ready`, `accepted`, `fixes`, `canceled`.
- The repo of a ticket always comes from its link (local row with a GitHub issue or PR number, or
  Linear attachment), as a `(repo, number)` pair for issues and PRs alike; the label mapping and
  `default_repo` apply only to tickets that have no link. Two different links, a PR in another repo
  than the issue or than the stored PR, or a number already owned by another ticket skip the
  ticket (`link_conflict`, `gh_issue_taken`) and leave its row untouched: a changed repo never
  carries the stored PR number over. Manual `bridge link` requires an explicit positive
  `--pr N` or `--clear-pr` when changing the repository of a ticket with a stored PR.
- `waiting_decision` is recomputed from facts on every sync: open questions, a pending
  re-approval after a spec change, Linear's `Needs decision` workflow state or the
  `state:needs-decision` label. A label-only change appears in the sync plan. `linear_bridge.reconcile_ticket`
  applies the same rule inside the transactions of `ask`, `answer`, `record` and `update_spec`.
- `decisions.record` = `prepare` (validation, worktree, symlink check: before anything is
  published) -> `post_comment` -> `insert` (one `BEGIN IMMEDIATE` transaction; the
  `.ai/decisions/<LIN>.md` write is its last step, so a refused write rolls the decision back and
  it is active only after the file exists). It never commits, supersedes prior active decisions,
  refuses a decision whose spec SHA or QA head differs from the ticket's current one
  and never clears the ticket's `qa_head`. A preflight `StaleDecision` makes zero Linear calls.
  If the version moves during publication, `insert` rechecks freshness and rolls back. The comment
  remains in Linear. `record` returns `stale=true`, `ticket_id`, `reason` and `linear_comment_id`
  (null if unavailable). The CLI exits 1 and reports the posted comment. A direct decision (no
  question) also closes (`stale`) the ticket's open questions of that version, so answering one of
  them later is `late_answer_superseded`. `decisions.validate` returns
  `valid=False` (CLI exit 1) on spec SHA change, new commit after QA (`head != qa_head` or missing
  `head` when `qa_head` is recorded), canceled ticket, or invalidated/superseded record.
- `decisions.update_spec` on a real change invalidates the active decision (`spec_sha_changed`),
  drops the ticket's `qa_head`, closes open questions of the old version as `stale`, and moves the
  ticket to `spec_waiting` (queue skips it) until a new decision is recorded.
- `questions.ask` binds the question to the ticket's spec SHA and QA head of that moment (an
  argument that differs from the ticket's current value is refused). The derived dedupe key
  contains both, so identical wording for a newer version is a new question. Only an open question
  deduplicates: asking again after a closed one takes the next free generation of the derived key
  (`<key>:r2`, ...); an explicit key that belongs to a closed question is refused. It marks the ticket waiting and delegates notifications
  to `notify.send` (non-blocking -> digest; blocking -> macOS desktop up to
  `notify_blocking_per_day`, deduped, overflow -> digest).
- `questions.answer` accepts only when the ticket's current spec SHA and QA head equal those of
  the question and of the `--spec-sha`/`--head` arguments; otherwise the result is `stale`
  (`late_answer_spec_changed`, `late_answer_head_changed`, `late_answer_superseded`,
  `needs_spec`, `ticket_canceled`, `question_closed`; CLI exit 1). `late_answer_superseded` looks at
  the whole decision history of the ticket since the question was asked (any direct decision, or
  one on another version, whether active or already superseded), not only at the last active one.
  A question with no spec SHA is never given one by its answer: `needs_spec`. The check runs in a `BEGIN IMMEDIATE`
  transaction before publishing and again in the transaction that writes the decision (the Linear
  comment is posted in between; a comment posted for an answer rejected there is reported in
  `linear_comment_id`). A rejected answer only closes its question and recomputes the ticket's
  waiting flag and state; it changes no decision, spec or QA head.
- `queue.rank` requires the exact `state:agent-ready` label for stories, otherwise
  `skip_reasons` includes `not_agent_ready`. Waiting still takes precedence if both OM labels
  are present. Block parents retain their existing `block_parent` / `include_blocks` behavior.
  The queue also skips tickets the supervisor holds: a `deferred` row with `ready_at IS NULL`
  (`supervisor_deferred`) and any ticket in `retry_stops` (`retry_exhausted`), as the B-sup
  contract asks of queue readers.

## B-sup — supervisor, deferrals and ticket budget (SQLite v5)

- `supervisor.once(*, timeout=48) -> dict` runs on the main thread under a
  nonblocking `locks/supervisor.lock`. The real-time alarm allows headroom for
  SQLite's native busy timeout within a 60-second pass. Timeout raises
  `TimeoutError`. A concurrent pass returns `busy`. Normal results include
  `ingested`, `lost`, `orphans`, `errors`, `resume`, `ready`, `deferred`,
  `notifications`, `reap` and `disk`. The last two are plans only.
- v5 extends the attempts CHECK and final states with `lost`. Ingest inboxes
  before checking hc. Recover a missing intent address only from a unique
  `ah.attempt` match. Only a launched/running attempt with an explicit hc
  `not_found`, no matching label and no pending inbox report becomes lost.
  Release holds in the same transaction. Repair missing start and lost end
  events, including terminal and evidence, without rerecording them.
  An hc transport error skips reconciliation and L0 detection for this pass.
- `supervisor_outage` tracks the first observation of a missing, done, error
  or finished L0. The selector defaults to `role=l0`, grace to 10 minutes.
  Override `policy.l0_terminal_label` and `policy.l0_grace_minutes` in
  `$AH_CONFIG_DIR/supervisor.toml`. A healthy observation resets the episode.
  Reuse one private resume path and one notification key during the episode.
  Only report paths and selected metadata go into that file.
- `supervisor.defer(task_id, *, resume_at=None, screen=False) -> dict` accepts
  exactly one condition. Store one `deferred` row per ticket with reason
  `resume_at` (timezone required) or `screen_locked`. Queue readers should
  skip matching `task_id` while `ready_at IS NULL` and all tickets in
  `retry_stops`. A ready row remains until a new intent or replacement.
  The supervisor queues a deduplicated parent notice for L0 to retry. It never
  replays stored commands. Optional v6 `tickets` contribute queue metadata to
  the resume file. Optional v7 `packages` contribute one row per deferred request.
  Screen waits require a confirmed unlock. `build_slot_busy` and `qa_lock_busy` also
  require a successful nonblocking probe of the corresponding app lock. L0 retries.
- The generated plist appends the directory of `clients.gh` to the system PATH.
  Under the supervisor lock a pass truncates `logs/supervisor.log` above 5 MiB in place.
- `retry.note(task, layer) -> dict` and `retry.status(task) -> dict` return
  `task_id, used, limit, review_rounds, review_rounds_max, exhausted, reason, events`.
  Each accepted note appends a timestamped `retry_events` row under BEGIN
  IMMEDIATE. Use the greater of cumulative adjudicated rounds and autofix notes.
  Either limit stops the ticket. A trigger checks the persisted stop again
  at intent insertion. One notification key per ticket covers both limits.
  Supervision repairs stops missing their alert. CLI launch resolves the
  task from the explicit ID, owning run or name and pins it for validation
  under dispatch.lock. Dry runs bypass this gate. A quota refusal exposes
  only a reason in Block A, so the CLI rechecks compatible routes for the
  earliest known reset without reserving or starting anything.
