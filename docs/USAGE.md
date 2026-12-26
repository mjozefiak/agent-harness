# Using ah

`ah` starts, tracks and cleans up coding agents in `hc` terminals, and decides
whether an account may start another one. Standard library only, Python 3.11+.

## 1. Install

From the repository root, link the wrapper into `~/.local/bin`. It picks
`/opt/homebrew/bin/python3` or a 3.11+ `python3` from PATH and keeps the
caller's working directory.

```sh
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/bin/ah" "$HOME/.local/bin/ah"
export PATH="$HOME/.local/bin:$PATH"
ah config validate          # prints OK
python3 -m unittest discover -s tests   # optional; uses temporary state directories
```

`AH_STATE_DIR` (default `~/.lintel-agents`) holds `state.db`, `ledger.jsonl`,
`accounts.json`, the lock files, `inbox/` (one directory per Codex attempt), `private/`
(launch manifests) and `trash/` (cleaned-up worktrees). A `STOP` file there blocks every
start. Local overrides live outside it, in `~/.config/agent-harness/local.toml`
(`AH_CONFIG_DIR` changes the directory); an old `ah-local.toml` in the state directory is moved
there on first use, with a warning. Keep credentials out of all configuration.

## 2. Configuration

Defaults live in `config/*.toml`; `local.toml` is merged on top (tables merge,
arrays replace). Account switches and owner confirmations in `accounts.json` win
over both, and billing rules cannot be overridden.

```sh
ah config show [--json]
ah config validate
```

- `[clients]` in `providers.toml`: absolute path of each client (`claude`, `codex`,
  `agy`, `opencode`, `hc`, `gh`, `ah`). Agents are started by that path, with `PATH` set to the
  harness bin directory, Node directory, hc and client directories, then
  the fixed `policy.agent_path` list. The launcher passes the absolute path
  to `ah` in `AH_BIN` and the prompt. `ah` itself runs `hc` and `agy` by the same
  paths (one helper, `config.client_path`), so it works under launchd's bare `PATH`;
  a launch refuses to record anything when the configured `hc`, `ah` or agent client
  is not an executable file. Override any of them in `local.toml` for nonstandard installations.
- `[commit.coauthors]` in `providers.toml`: the `Co-Authored-By` trailer `ah commit` adds, by
  the attempt's canonical model ID. Only the Claude models ship with one; add the others in
  `local.toml` (`"gpt-6.2-sol" = "Codex <address>"`). A model without an entry gets no trailer
  (and, for Codex and Gemini, no warning).
- `[policy]` keys worth knowing: `pace_burst` (1.5), `pace_relax_hours` (12),
  `pace_timezone` (Europe/Warsaw), `codex_stale_margin` (5 points per 24 h),
  `confirmation_valid_days` (30), `peak_lookahead_minutes` (30),
  `disk_min_free_gb` (25), `notify_blocking_per_day` (3),
  `reported_terminal_grace_seconds` (86400), `trash_retention_days` (7), `reports_root`
  (`~/.lintel-agents/reports`; agent reports go to `<reports_root>/<YYYY-MM-DD>`).
- `[accounts.<id>.boost]` in `local.toml`: a temporary, owner-approved cap for one subscription,
  `cap_percent = 98` and `until = "2027-01-04T00:00:00Z"`. Until that time it replaces the cap of
  every window of the account and switches its daily pace off; afterwards the normal rules return
  by themselves. Billing guards are not affected.
- `[accounts.anthropic-private.last_good_meter]` in `local.toml`: `max_age_minutes = 15` (1 to 15) and
  `until = "2027-01-04T00:00:00Z"`. Until that time, when the usage endpoint answers HTTP 429, a start is
  decided from the last successful reading if it is at most that old. The points of agents that ended after
  that reading stay counted; caps, pace, reservations and the billing guard apply as usual. The refusal still
  stands for any other error, a window that has reset since or had not started, paid usage not known to be off, and models that
  need a live proof (Fable). The decision's reason and `meter_before.meta.last_good` give the reading's age;
  `ah usage` keeps showing the 429. Only this account may have the key. Usage outside `ah` (your own sessions)
  since that reading is not seen, so keep the cap below 100%.
- `[accounts.anthropic-company.paid_usage]` in `local.toml`: the owner accepts that account although its paid usage is
  switched on, up to `max_used_minor` (cents) in `currency`, until `until`. End it with the
  billing month, because the spent amount then starts again from zero. Set the amount to what is already spent: any new
  charge, another currency or an unreadable amount then denies the next start. An agent that is already
  running is not stopped, so keep the account's cap well below 100%. `until` may lie at most 31 days ahead,
  and agents on the account are started with an `availableModels` list without Fable, which bills credits.
- A corrupt `accounts.json` stops every start with a readable message
  (`accounts.json is unreadable (...)`) until it is fixed or restored.

## 3. State and ledger

```sh
ah state init | ls [--active] | show ATTEMPT_ID_OR_NAME
ah ledger tail -n 10
ah ledger stats --since 2026-12-01 [--by-effort]
ah verdict ATTEMPT_ID accepted|rejected|escalated   # orchestrator only, after checking the work
```

A name selects its active attempt, else the newest match. Names stay reserved while
a reported attempt awaits a verdict. Ledger commands only read.

## 4. Quota, budget and accounts

```sh
ah usage [--json] [--fresh]
ah budget check --profile PROFILE [--model M] [--account A] [--batch] [--fresh] [--json] [--est WIN=PTS]
ah account NAME status [--json]
ah account NAME on|off
ah account go identity
ah account go confirm-no-balance [--note TEXT]   # and: unconfirm-no-balance
ah account NAME confirm fable-included           # and: unconfirm
```

Meters only read; they never consume quota. Healthy readings are cached 60 s
(`--fresh` bypasses). A missing required window (Claude `week`, Go `month`), a
stale or rate-limited reading, or an unconfirmed billing guard **blocks** the
start. A reading must be newer than the last reservation release, and is read
again if a release lands while it is being read.

**Unstarted 5h window.** Until somebody uses a Claude account, its five-hour window
has no reset time: the endpoint sends `utilization` 0 and `resets_at: null`. That exact
answer reads as 0% with no reset (`ah usage` shows `-`); the week, the billing guard,
caps and held points are checked as usual. Any other window without a reset time is a
read error. Such a stored reading is not used by `last_good_meter`.

**Pace.** Each paced window (Claude `week`, Fable, Go `month`) gets a daily
allowance: `(cap - used at the start of the local day) / days to reset`, times
`pace_burst`. The start-of-day figure is the first reading of the day in
Europe/Warsaw, kept in `state.db`. Both usage and budget checks record the
effective reading, even when a route is skipped. The allowance counts what this day already
used plus held reservations. In the last `pace_relax_hours` before reset only the
cap applies; 5h windows are cap-only. A denial carries `resume_at` (next local
midnight, peak end, ...).

**Codex.** A still-open week gains `codex_stale_margin` points per 24 h of age. When a window
reset after the latest rollout (`read_at < resets_at <= now`), `ah budget check` refuses
(fail closed): the counter is not estimated and no day baseline is written for that window.
`ah usage` shows the window as sampled, marked `stale: refresh`. Refresh the counter with
`codex exec --skip-git-repo-check -s read-only -m gpt-6.2-sol "Reply with the single word: ok"`
and retry `ah budget check --fresh --profile worker-web`. The first fresh reading sets the
day's baseline. A reading with no reset still needs a release older than itself, even after
the two-minute retry hint.

**Go peak.** A model route marked `skip_peak` hands over to the next route during
the peak; batch/routine work is deferred until the peak ends; other work is
charged double once.

**Accounts.** `stage24` is an alias for `anthropic-company`. Enabling it needs a
live reading with `extra_usage.is_enabled == false`. A legacy `DISABLE-<account>`
or `DISABLE-<account>.off-*` file in the state directory switches the account off
until `accounts.json` says otherwise; such files are never removed.
`ah account NAME status` shows the switch, its source, each confirmation with
its expiry, and whether the guard lets a start through right now, with the reason.

**Owner confirmations** (valid 30 days, then repeat them; the guard says which is due):

1. Go: in the OpenCode Console "Use balance" is off, then
   `ah account go confirm-no-balance`.
2. Stage24: extra usage is off (checked live by `ah account stage24 on`).
3. Fable: only if Fable is included in the plan, `ah account anthropic-private confirm fable-included`.
   Even an explicit Fable selection requires live proof and a separate quota
   reservation. Default routes omit Fable. Fable advisors are disabled.

**Go via opencode** is disabled in `providers.toml`. Only `claude-go` is enabled.
`ah account go identity` compares the active `opencode-go` API key with the
Keychain key in memory. Missing, conflicting or OAuth credentials give
`unknown`. Enable `opencode` in `accounts.go.clients` only after a `same`
result and a check that only free models are reachable outside Go.

## 5. Worktrees and launch

```sh
ah worktree new lintel feature/my-ticket [--base origin/main] [--run-id RUN_ID]
ah launch --profile routine --name preview --brief ./brief.md --cwd "$PWD" \
  --client claude --model haiku --effort low [--report-dir DIR] [--dry-run]
```

Worktrees go under the repository's base directory. Workers and QA need a
registered worktree; launch ties the attempt to the owning run. Use `--role` for
a legacy role; `--account`, `--client`, `--model`, `--effort` narrow the routes.
Estimates are supplied by the budget; override per window with
`--est-points 5h=1 --est-points week=0.2`. `--batch` marks batch work for peak
policy.

`--dry-run` only prints the `hc run` command. A real launch checks STOP,
ownership, concurrency and budget, records an intent and its reservation,
starts the terminal, then stores the terminal address. If anything goes wrong
between the terminal start and that write, the attempt stays in `intent`; the
unique `ah.attempt` label lets `ah wait` or `ah done` recover the address, and a
second launch of the same ticket is refused while the intent is live. Both
commands can restore a missing start in the ledger without duplicating it. The
guarded "trust this folder" answer happens after the dispatch lock is released.

Every mode can report. The report directory is `--report-dir` (it must exist) or else
`<policy.reports_root>/<YYYY-MM-DD>` (default `~/.lintel-agents/reports/<date>`), which the launcher
creates; the path of the brief is never used. Codex gets `--add-dir` for the report directory and
for its own `$AH_STATE_DIR/inbox/<attempt>/`, and nothing else of the state directory. Every
directory a sandboxed Codex may write (`--cwd` unless the sandbox is read-only, `--add-dir`,
`--report-dir`) is checked in both directions (it may neither contain nor lie inside): the
worktree of any other attempt and its Git directory, the protected checkouts, the whole state
directory (only `<state dir>/reports` is allowed), the configuration directory and the checkout
`ah` runs from; inside its own worktree it may write, but it may not be widened above it. A
report path that goes through a symbolic link (below `reports_root` or the state directory) is
refused, and `<state dir>/reports` is allowed only as a real directory. A
refusal happens before anything is recorded. Claude
research gets Bash and Write, agy research skips prompts. `--model` accepts an alias
(`sonnet`) or a full ID (`claude-sonnet-5-6`). "Read-only" for
research is a brief rule, not a sandbox. `claude-go` and `anthropic-company`
refuse to start without their own `claude_config_dir`.

## 6. Reports, waiting, cleanup

```sh
ah done [ATTEMPT_ID_OR_NAME] --status completed|blocked|failed --report ./report.md
ah wait RUN_ID --mode all --timeout 120
ah wait ATTEMPT_ID ah.attempt=OTHER --mode any --timeout 30
ah reap [--apply]
ah disk [--apply]
ah notify send "QA" "Approval requested" --dedupe-key lin-42-qa --blocking
ah notify digest [--ack]
ah notify retry
ah lock qa --repo lintel --timeout 0 -- ./run-qa
ah lock build --repo lintel -- swift build
```

Inside an agent omit the attempt: `AH_ATTEMPT_ID` is used. A sandboxed Codex agent
(`AH_SANDBOXED=1`) cannot write `state.db`, so its `ah done` only leaves
`inbox/<id>/done.json`; `ah wait` (on every poll), `ah reap` and `ah commit` record it first,
check it against the launch manifest and the report directory, and tell the parent terminal.
For everyone else `ah done` writes the
report, releases the reservation, reads a fresh meter for **that attempt's account
only**, closes its own finished terminal and tells the parent terminal. It is
also accepted for an attempt still in `intent`. An unreachable parent leaves a
queued message; `ah notify retry` retries it up to 5 times and then gives up, and
gives up at once on a parent address that no longer exists.

The attempt's recorded terminal address is the source of truth. `ah` asks
`hc get ADDRESS --json` for labels and status; the label `ah.attempt` only
recovers the address of an attempt stuck in `intent`. `ah wait` prints one JSON
array. In `all` mode it returns when every attempt reported or ended; a blocked
terminal returns early with a screen excerpt (Gemini's startup auth block gets
15 s); a terminal that ended without a report returns early too. It follows one
`hc events` stream per attempt, and rides out an `hc` restart until the timeout
(exit 1 on timeout).

**`ah reap --apply` and `ah disk --apply` are disabled** until Block B: they exit 2 with
`reap apply disabled until Block B (see docs/FOLLOWUPS.md)` (or `disk apply ...`) and change nothing.
The Python functions that move or delete raise `CleanupDisabled` the same way.
The plans (`ah reap`, `ah disk`) work. The rest of this section describes what `--apply` will do once
the open points in `docs/FOLLOWUPS.md` are closed.

`ah reap` and `ah disk` print plans; `--apply` (when enabled) rechecks and executes. Reap only
touches worktrees registered in `state.db` and terminals carrying its own label
and attempt: pushed, clean, inactive, merged (ancestry or exact merged-PR tip).
Foreign terminals that vanish during planning are not errors. Submodules: the
checkout must be clean, pushed and without stash, otherwise the worktree is left
with a reason. The check covers all references and reflogs, including local tags in
nested and deinitialized repositories.

**Reap never deletes a worktree.** `--apply` moves it, with its Git directory and submodule
repositories, to `$AH_STATE_DIR/trash/<date>/<name>/` (`tree/`, `gitdir/`, `trash.json`) and
purges a trash folder only after `trash_retention_days` (7). To restore one, move `tree` and
`gitdir` back to the paths in `trash.json` and run `git worktree repair <path>`. Disk only watches the volume of
the state directory and removes untracked `.build/` caches below the threshold.

`ah reap --apply` and `ah disk --apply` read `hc` anew for every worktree or cache they
move, after the slow lookups (merged-PR query) and right before the move; nothing is
carried over from an earlier item.

### Committing for a sandboxed agent

Codex in `workspace-write` cannot write the worktree's Git directory, and the sandbox is
deliberately not widened (a writable `.git` allows hooks and config that run outside it). Such
an attempt only edits files, ends with `ah done` and names a proposed commit message in its
report (`templates/brief-rules.md`). The orchestrator then commits from outside the sandbox:

```sh
ah commit [ATTEMPT_ID_OR_NAME] -m "feat: the thing" [--push]
```

It needs an attempt that has reported or ended (not `intent`/`launched`/`running`) and no other
live attempt in that worktree. It proves the worktree belongs to the attempt's run, is a
registered unlocked worktree of a configured checkout on its own branch, and that the database,
the launch manifest (`private/attempts/<id>.json`, written by `ah launch`) and Git agree on it:
`.git` points to the worktree's own Git directory, which points back, HEAD is on the manifest's
branch and descends from the launch commit. The whole commit runs under the dispatch lock, so a
launch cannot start in the worktree meanwhile. Hooks are disabled for every git command, push
included (`core.hooksPath=/dev/null`, `--no-verify`): `git add -A`, `git commit` with the
repository's own `user.name`/`user.email` and the model's `Co-Authored-By` trailer (a missing
entry warns only for Claude models). With nothing to commit it says so and succeeds. `--push`
needs the repository's `gh_config_dir` account (no token: refused before anything is
committed) and pushes the pinned commit SHA as `<sha>:refs/heads/<branch>` (never forced, no
tags, other credential helpers cleared); the token comes from `gh auth token` in that directory
and goes only into the push environment. The result is one JSON line
(`commit`, `committed`, `pushed`, `trailer`); a git failure is reported without git's output.

`ah notify digest` prints queued notices as JSON; `--ack` marks what it printed
as read. Build slots and the QA lock use the legacy lock files in
`$AH_STATE_DIR/locks`; the lock file records only the PID, program basename and UTC
time. The child does not inherit the descriptor.

## 7. Linear <-> GitHub bridge, queue, decisions and questions (B-bridge)

Configure `[bridge]` in `config/policy.toml` (overridable in `local.toml`):
`linear_cli`, `linear_team`, `default_repo`, `repo_labels` (e.g.
`"area:web" = "lintel-web"`), and `digest_hours` (`[9, 17]` in `policy.pace_timezone`).

```sh
ah bridge sync [--dry-run | --apply] [--repo REPO] [--team TEAM] [--json]
ah bridge ls [--state STATE] [--repo REPO] [--json]
ah bridge show LIN-124
ah bridge link LIN-124 --repo lintel --gh 532 [--pr 518 | --clear-pr]
ah bridge defer LIN-124 --until 2026-12-22T08:00:00Z --reason "screen locked"
ah bridge undefer LIN-124

ah queue next [--repo REPO] [--json]
ah queue ls [--repo REPO] [--all] [--json]

ah decision record LIN-42 --text "Use native sheet" --spec-sha SHA [--head HEAD] [--worktree DIR] [--reply-to COMMENT_ID]
ah decision qa-head LIN-42 --head HEAD
ah decision spec-update LIN-42 --spec-sha SHA
ah decision valid LIN-42 --spec-sha SHA [--head HEAD] [--json]
ah decision ls [LIN-42] [--json]

ah question ask LIN-42 --text "Show badge?" --recommendation "Hide by default" [--blocking] [--spec-sha SHA]
ah question digest [--ack] [--scheduled] [--json]
ah question answer 1 --text "Hide by default" [--spec-sha SHA] [--head HEAD] [--worktree DIR]
ah question ls [LIN-42] [--all] [--json]
```

- **Bridge (`ah bridge sync`)**: reads Linear via `linear api` (checks GraphQL `errors` even when
  the exit status is 0); issues live in Linear and PRs on GitHub, and the GitHub issue/PR links
  come from Linear attachments. The bridge **never writes to GitHub** and writes to Linear only the
  decision comment: `--apply` only records local `LIN <-> GH#` links, states and `blocks`
  dependencies in `state.db`. The default dry-run is read-only (it creates no file in the state
  directory and runs no migration; the copy of an active database without its `-shm` is read from
  a temporary copy). The repo of a ticket comes from its link, issue and PR alike; conflicting
  links (also a PR whose repo changed) skip the ticket and the plan says why. `unlinked` lists
  tickets with no GitHub issue. When moving a ticket with a PR to another repository manually,
  pass `--pr NUMBER` for the new repo or `--clear-pr` to discard the old link.
- **OM readiness.** Show the owner the proposed story before writing it to Linear. Apply
  `state:agent-ready` only after approval and the project’s Definition of Ready. Use
  `state:needs-decision` for outstanding decisions. It has the same effect as the workflow state
  `Needs decision`, including when both labels are present. Run `ah bridge sync --apply` after edits.
- **Queue (`ah queue next`)** requires `state:agent-ready` on stories. `ah queue ls --all` explains
  missing readiness with `not_agent_ready`. Parents remain excluded unless `--include-blocks` is set.
  The queue orders eligible tickets by active cycle first, then critical path
  depth and downstream unblocked count, then priority. Skips blocked, waiting-for-decision,
  deferred, block-parent, `build_ready` and terminal (`accepted`, `canceled`) tickets, and tickets
  the supervisor holds (a deferral that is not ready yet, an exhausted retry budget).
- **Decision registry (`ah decision`)**: records a Linear comment (`--reply-to` for replies),
  persists spec SHA and timestamp in `state.db`, and writes `.ai/decisions/<LIN>.md` in the
  project worktree (returning its path; committing stays with the orchestrator, and protected
  checkouts and symlinks are refused before anything is posted). The decision is active only once
  the file was written. `ah decision spec-update` voids the previous approval (the ticket returns
  to `spec_waiting`). `ah decision valid` exits 0 only while the spec SHA and QA HEAD match.
  A stale decision is refused before posting. If the version changes during posting, `record`
  exits 1 and reports the existing Linear comment (`linear_comment_id` with `--json`).
  Check that comment and the current version before retrying. No local approval was saved.
- **Non-blocking questions (`ah question`)**: `ask` marks the ticket `spec_waiting` so the queue
  moves on immediately. Only `--blocking` questions send macOS notifications (deduplicated, capped
  at `notify_blocking_per_day = 3`; overflow moves to the digest). `digest` collects open
  questions with recommendations (2x daily with `--scheduled`). `answer` records the decision via
  the registry and rejects late answers (spec or QA head differs from the question's, a later
  decision exists, or the question has no spec SHA) with exit 1 so stale approvals can never be
  used; a rejected answer changes no decision, spec or QA head. A direct `ah decision record`
  closes the ticket's open questions of that version. Identical wording for a newer spec is a new
  question, and so is asking again after a question was closed.

## 8. Receiving package and the `orchestrate` skill

```sh
ah bridge sync --apply
ah package build --block LIN-124 [--dry-run] [--force]
ah package build --pr lintel#412 [--dry-run]
ah package ls [--status deferred|ready|failed] [--json]
```

A package is what the owner tests once a Linear block is closed (or one feature, on request). The
default source reads the local bridge database. A block must have `is_block` set. Only its direct
`accepted` children contribute. For `--pr`, exactly one ticket must link to that repository and PR.
The reader uses `clients.gh` and the repository’s `gh_config_dir` to read each PR with `gh pr view`.
Both modes require a merged PR. Check `ah bridge show LIN-125` for missing links. Even `--dry-run`
checks that the merge SHA of each app PR is available locally. For tests, `--source-file blocks.json`
reads fixed `blocks` and `pulls` (see `tests/test_qa_package.py`).

The build slot covers creating the worktree at the newest app commit containing all the others
and running `CONFIGURATION=debug scripts/make-app.sh`. The worktree run closes on success or error.
The result is verified with `codesign --verify --deep --strict`, started once under `ah lock
qa` (`--qa-quit-after`, needs an unlocked screen) and written to
`$AH_STATE_DIR/packages/<block>-<UTC>/`: `Lintel-QA.app`, `launch.command` (own profile in `profile/`),
`card.md` (from `templates/test-card.md`: what changed, scenarios from the PR descriptions, light and
dark screenshots found in the tickets' QA artifacts, preview link, SHA), `package.json`, logs.
Scenarios come only from a "Test plan"/"Scenariusze" heading of a PR; nothing is invented. The same
commits are not built twice (`--force` builds again). A block with no app changes gets a card only.

**Deferral.** A locked or unknown screen, busy build slot or busy QA lock defers delivery.
If the QA lock is unavailable after compilation the unfinished package is discarded. In each case
the command prints `{"status": "deferred", "reason": ..., "resume_when": ...}`, exits with **75** and
keeps one `deferred` row per request in `state.db` (`ah package ls --status deferred`; Python:
`qa_package.deferred_requests()`). Reasons: `screen_locked`, `screen_unknown`, `build_slot_busy`,
`qa_lock_busy`. The supervisor signals L0 when the screen is unlocked and the relevant slot is free.
L0 rechecks and retries. Reusing an existing package clears the deferral too. Exit 1 indicates an
error. A failed build, signature check or first start leaves only `FAILED.txt` and available logs
(`build.log`, `codesign.txt`). The smoke process times out after `smoke_quit_after + 30` seconds.
The profile directory exists even with smoke disabled. `--dry-run` only reads and prints the plan.

Settings live in `[pkg]` of `config/policy.toml` (`app_repo`, `app_script`, `lock_timeout`, `smoke`,
`smoke_quit_after`, `preview_url`).

**Skill.** `skills/orchestrate/SKILL.md` is the L0 orchestrator's instruction (it replaces
`ORCHESTRATOR-PROMPT.md`). The orchestrator installs it: `ln -s "$PWD/skills/orchestrate"
"$HOME/.claude/skills/orchestrate"`.

See [CONTRACTS.md](CONTRACTS.md) for APIs and policies.

## Supervisor and ticket retries (Block B)

Run a single pass manually with `bin/ah supervise --once`. It prints JSON. A second
pass while the first holds the supervisor lock returns `{"busy": true}`. The command
ingests reports, matches attempts to terminals, retries notifications and prints
the reap and disk plans. Cleanup apply remains disabled. No model or agent is
started by this command.

### Install the five-minute job on macOS

From the checkout that will stay installed, run the following as the owner.

```sh
bin/ah config validate
bin/ah-supervisor-install
```

The installer creates the log directory and writes
`$AH_STATE_DIR/local.ah-supervisor.plist`. Use `--output PATH` for another
destination. Inspect the plist, then run the printed `launchctl bootstrap`
command as the console user to enable it for this login. The generator never
loads the job. To unload it, run
`launchctl bootout "gui/$(id -u)/local.ah-supervisor"`. For automatic loading at
subsequent logins, the owner can select
`--output "$HOME/Library/LaunchAgents/local.ah-supervisor.plist"` when generating.
The plist pins the checkout, state directory and any explicit `AH_CONFIG_DIR`.
It runs every 300 seconds with the system PATH plus the directory of `clients.gh`.
Regenerate the plist and reload the job after changing that path. Use the Homebrew Python
at `/opt/homebrew/bin/python3`. Logs go to `$AH_STATE_DIR/logs/`, normally
`~/.lintel-agents/logs/`. A pass truncates `supervisor.log` above 5 MiB.

The default L0 label matches `ah launch --profile l0`. For an L0 started with
`--role l0-orchestrator`, use the following override in
`~/.config/agent-harness/supervisor.toml` (or `$AH_CONFIG_DIR/supervisor.toml`).
This file has its own schema, separate from `local.toml`.

```toml
[policy]
l0_terminal_label = "role=l0-orchestrator"
l0_grace_minutes = 10
```

After ten minutes of observed absence, completion or error, the supervisor
writes `$AH_STATE_DIR/resume/<UTC>.md` and sends one blocking notification
per outage, subject to the desktop cap. Resume L0 with that file. Check
`ah state ls --active` and use `ah wait` on existing attempts before launching
anything. Inspect `lost` attempts and `orphans` against their terminal addresses
and ledger evidence. A failed hc scan leaves attempt states alone.

### Defer work and record retries

```sh
ah supervise --defer LIN-42 --resume-at 2026-12-26T08:00:00Z
ah supervise --defer LIN-43 --screen
ah retry note LIN-42 --layer rescue
ah retry status LIN-42
```

An explicit deferral prints the row and exits 75. A real `ah launch` that cannot
verify the QA screen or finds all routes denied with a known reset also queues
the task and keeps its usual refusal exit 1. Continue with other tickets.
The supervisor checks the clock and reads the screen lock state with `ioreg`.
Unknown screen state keeps QA waiting. Once ready, it hands the task back to
the unique live L0 with a `READY` message. L0 rechecks eligibility and retries
through `ah launch` or `ah package build`. A successful intent clears the task
from the queue. If L0 is absent the ready work remains in the resume file.

Use the same ticket ID for every run, including `--task-id` on standalone launches.
Record each consumed retry exactly once with `--layer rescue|client|escalation|autofix`.
Each note counts toward `policy.retry_budget_per_ticket` (default 3). An autofix
also counts as a review-to-fix round, limited by `policy.review_rounds_max`
(default 3). The last note succeeds with `exhausted: true`. Further notes and
real launches are refused. One alert points to `ah retry status TASK`, which
shows the layer history and UTC times. Use the existing `[policy]` section of
`local.toml` to configure the two limits.
