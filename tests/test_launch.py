import contextlib
import io
import json
import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from ah import cli, config, launch, ledger, manifest, paths, state
from support import IsolatedTest


@dataclass
class Decision:
    allowed: bool = True
    reason: str = "ok"
    reservation: tuple = (state.Reservation("5h", 1, 15),)
    meter_before: dict | None = None


class LaunchFixture(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        self.cwd = self.root / "cwd with spaces"
        self.cwd.mkdir()
        self.brief = self.root / "brief with spaces.md"
        self.brief.write_text("test prompt should not be read by the launcher")
        for client in ("claude", "codex", "agy", "hc"):  # clients are started by absolute path from config
            program = self.home / ".local/bin" / client
            program.parent.mkdir(parents=True, exist_ok=True)
            program.write_text("#!/bin/sh\n")
            program.chmod(0o755)
        env = patch.dict(os.environ, HOME=str(self.home), HC_TERMINAL_ID="t31p", UNRELATED_TOKEN="secret")
        env.start()
        self.addCleanup(env.stop)
        budget = patch.object(launch.budget, "check", create=True,
                              return_value=Decision(meter_before={"source": "test"}))
        self.check_budget = budget.start()
        self.addCleanup(budget.stop)
        trust = patch.object(launch.trust, "prepare", return_value=True)
        self.prepare = trust.start()
        self.addCleanup(trust.stop)
        version = patch.object(launch, "_client_version", return_value="1.2.3")
        version.start()
        self.addCleanup(version.stop)
        hc = patch.object(launch, "_run_hc", side_effect=self.mock_hc)
        self.hc = hc.start()
        self.addCleanup(hc.stop)

    def mock_hc(self, argv, timeout=30):
        if argv[1] == "run":
            attempt_id = next(x.split("=", 1)[1] for x in argv if x.startswith("ah.attempt="))
            attempt = state.find_attempt(attempt_id)
            self.assertEqual(attempt["status"], "intent")
            self.assertEqual(state.active_reservations("anthropic", "anthropic-private")[0]["points"], 1)
            return self.response(argv, {"terminal": {"address": "t1b"}})
        self.fail(f"unexpected hc operation: {argv[1]}")

    @staticmethod
    def response(argv, obj=None, code=0, stderr=""):
        return subprocess.CompletedProcess(argv, code, stdout=json.dumps(obj) if obj is not None else "",
                                           stderr=stderr)

    def start(self, role="routine", name="agent", **overrides):
        return launch.launch(role, name, self.brief, self.cwd,
                             {"model": "haiku", "effort": "low", "est_points": {"5h": 1}, **overrides})


class LaunchTests(LaunchFixture):
    def test_budget_intent_spawn_state_and_ledger_in_order(self):
        attempt_id = self.start()
        attempt = state.find_attempt(attempt_id)
        self.assertEqual((attempt["status"], attempt["terminal"], attempt["parent_terminal"]),
                         ("launched", "t1b", "t31p"))
        self.assertEqual(attempt["meter_before"], {"source": "test"})
        self.check_budget.assert_called_once_with("anthropic-private", "claude-haiku-5-5", "routine",
                                                  est_points={"5h": 1}, batch=True)
        command = self.hc.call_args.args[0]
        self.assertIn("--outlive-parent", command)
        self.assertIn("t31p", command)
        self.assertIn("CLAUDE_CONFIG_DIR", command)
        self.assertIn(f"ah.attempt={attempt_id}", command)
        self.assertIn(f"AH_ATTEMPT_ID={attempt_id}", command)
        self.assertIn(f"AH_STATE_DIR={paths.state_dir()}", command)
        self.assertIn("client", attempt.keys())
        self.assertNotIn("secret", " ".join(command))
        self.assertNotIn("test prompt", paths.ledger().read_text())
        self.assertIn("brief-rules.md", command[-1])
        self.assertIn(str(self.brief), command[-1])
        event, = ledger.read()
        self.assertEqual((event["ev"], event["cli_version"]), ("start", "1.2.3"))
        with self.assertRaisesRegex(launch.LaunchError, attempt_id):
            self.start()
        self.hc.assert_called_once()

    def test_budget_denial_and_capacity_conflict_never_spawn(self):
        self.check_budget.return_value = Decision(allowed=False, reason="weekly allowance reached")
        with self.assertRaisesRegex(launch.LaunchError, "weekly allowance reached"):
            self.start()
        self.prepare.assert_not_called()
        self.hc.assert_not_called()
        self.assertFalse(state.attempts())
        self.check_budget.return_value = Decision()
        with patch.object(state, "record_intent", side_effect=state.CapacityError("race")):
            with self.assertRaisesRegex(launch.LaunchError, "quota reservation changed"):
                self.start()
        self.hc.assert_not_called()

    def test_missing_hc_or_ah_refuses_before_any_state_is_written(self):
        (self.home / ".local/bin/hc").unlink()
        with self.assertRaisesRegex(launch.LaunchError, "hc executable not found"):
            self.start()
        (self.home / ".local/bin/hc").write_text("#!/bin/sh\n")
        (self.home / ".local/bin/hc").chmod(0o755)
        self.local_toml.write_text(f'[clients]\nah = "{self.root}/missing/ah"\n')
        with self.assertRaisesRegex(launch.LaunchError, "ah executable not found"):
            self.start()
        self.assertEqual(state.attempts(), [])
        self.assertEqual(state.active_reservations("anthropic", "anthropic-private"), [])
        self.hc.assert_not_called()

    def test_a_directory_is_not_an_executable_client(self):
        (self.home / ".local/bin/hc").unlink()
        (self.home / ".local/bin/hc").mkdir()
        with self.assertRaisesRegex(launch.LaunchError, "hc executable not found"):
            self.start()
        self.assertEqual(state.attempts(), [])
        self.hc.assert_not_called()

    def test_every_attempt_gets_a_private_manifest_before_the_agent_exists(self):
        attempt_id = self.start()
        record = manifest.load(attempt_id)
        self.assertEqual((record["model"], record["client"], record["cwd"], record["worktree"]),
                         ("claude-haiku-5-5", "claude", str(self.cwd), None))
        self.assertEqual(oct(manifest.path(attempt_id).stat().st_mode & 0o777), "0o600")
        self.assertFalse((paths.inbox() / attempt_id).exists())  # only a sandboxed client gets an inbox
        manifest.path(attempt_id).chmod(0o666)
        with self.assertRaisesRegex(ValueError, "not trustworthy"):
            manifest.load(attempt_id)

    def test_codex_runs_sandboxed_with_only_its_report_and_inbox_directories_writable(self):
        self.enterContext(patch.dict(os.environ, AH_STATE_DIR=str(self.root / "state")))
        reports = self.root / "briefs-root" / "reports"
        reports.mkdir(parents=True)
        brief = self.root / "briefs-root" / "briefs" / "b.md"
        brief.parent.mkdir()
        brief.write_text("x")
        self.hc.side_effect = lambda argv, timeout=30: self.response(argv, {"terminal": {"address": "t1b"}})
        attempt_id = launch.launch("review-extra", "cdx", brief, self.cwd,
                                   {"model": "gpt-6.3-astra", "client": "codex", "est_points": {"5h": 1},
                                    "report_dir": str(reports)})
        command = self.hc.call_args_list[0].args[0]
        dirs = [command[i + 1] for i, a in enumerate(command) if a == "--add-dir"]
        inbox = paths.inbox() / attempt_id
        self.assertEqual(sorted(dirs), sorted([str(reports), str(inbox)]))
        self.assertIn("AH_SANDBOXED=1", command)
        self.assertTrue(inbox.is_dir())
        self.assertEqual(manifest.load(attempt_id)["report_dir"], str(reports))

    def test_the_full_model_id_and_its_alias_are_the_same_route(self):
        cfg = config.load()
        repo = cfg["repos"]["lintel"]
        for role in ("impl", "qa", "research-code", "routine"):
            seen = []
            for model in ("sonnet", "claude-sonnet-5-6"):
                route = next(launch._routes(cfg, repo, role, cfg["roles"][role], "n", self.brief, self.cwd,
                                            {"model": model}, (), None, "a_0000000000000001"))
                seen.append((route.model, route.account, route.client))
            self.assertEqual(seen[0], seen[1], role)
        with self.assertRaisesRegex(launch.LaunchError, "claude-sonnet-5-5.*for review.*claude-opus-5-6"):
            next(launch._routes(cfg, repo, "review", "review", "n", self.brief, self.cwd,
                                {"model": "claude-sonnet-5-5"}, (), None, "a_0000000000000001"))

    def test_definite_hc_failure_releases_reservation_and_sanitizes_error(self):
        self.hc.side_effect = [
            self.response([], code=1, stderr="SECRET"),
            self.response([], {"terminals": []}),
        ]
        with self.assertRaisesRegex(launch.LaunchError, "hc launch failed") as err:
            self.start()
        self.assertNotIn("SECRET", str(err.exception))
        self.assertEqual(state.attempts()[0]["status"], "failed")
        self.assertEqual(state.active_reservations("anthropic", "anthropic-private"), [])
        self.assertEqual([x["ev"] for x in ledger.read()], ["end"])

    def test_missing_program_is_definite_failure(self):
        self.hc.side_effect = FileNotFoundError("hc")
        with self.assertRaisesRegex(launch.LaunchError, "hc launch failed"):
            self.start()
        self.assertEqual(state.attempts()[0]["status"], "failed")

    def test_uncertain_launch_resolves_by_label_only(self):
        self.hc.side_effect = [subprocess.TimeoutExpired("hc", 45),
                               self.response([], {"terminals": [{"address": "t1ef"}]})]
        attempt_id = self.start()
        self.assertEqual(state.find_attempt(attempt_id)["terminal"], "t1ef")
        self.assertEqual(self.hc.call_args.args[0],
                         [str(self.home / ".local/bin/hc"), "ls", "--all", "--json", "--label",
                          f"ah.attempt={attempt_id}"])

    def test_transport_failure_without_proven_result_keeps_intent(self):
        self.hc.side_effect = [
            self.response([], code=5, stderr='{"error":{"kind":"unavailable"}}'),
            self.response([], {"terminals": []}),
        ]
        with self.assertRaisesRegex(launch.LaunchError, r"launch uncertain for a_"):
            self.start()
        attempt = state.attempts()[0]
        self.assertEqual(attempt["status"], "intent")
        self.assertTrue(state.active_reservations("anthropic", "anthropic-private"))
        with self.assertRaisesRegex(launch.LaunchError, attempt["attempt_id"]):
            self.start()

    def test_ledger_io_error_retains_live_attempt(self):
        with patch.object(ledger, "append", side_effect=OSError("cannot write")):
            with self.assertRaisesRegex(launch.LaunchError, r"persist launch result for a_"):
                self.start()
        self.assertEqual(state.attempts()[0]["status"], "launched")

    def test_blocked_trust_fallback_logs_action(self):
        self.prepare.return_value = False
        self.hc.side_effect = [
            self.response([], {"address": "t2a"}),
            self.response([], {"status": {"state": "blocked"}}),
            subprocess.CompletedProcess([], 0, stdout="Do you trust this folder?\n❯ 1. Yes, I trust this folder\n",
                                        stderr=""),
            self.response([]),
        ]
        self.start()
        self.assertEqual(self.hc.call_args.args[0], [str(self.home / ".local/bin/hc"), "keys", "t2a", "enter"])
        # The fallback acts after the dispatch lock is released and is not part of the ledger event.
        self.assertNotIn("trust_fallback_accepted", next(ledger.read()))

    def test_trust_fallback_runs_after_the_dispatch_lock_is_released(self):
        import fcntl
        self.prepare.return_value = False
        seen = []

        def fallback(terminal, client):
            with (paths.state_dir() / "dispatch.lock").open("a") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen.append("free")
                except BlockingIOError:
                    seen.append("held")
            return True

        with patch.object(launch, "_fallback_trust", side_effect=fallback) as call:
            self.start()
        self.assertEqual(seen, ["free"])
        call.assert_called_once_with("t1b", "claude")

    def test_a_missing_client_executable_refuses_before_any_state_is_written(self):
        (self.home / ".local/bin/claude").unlink()
        with self.assertRaisesRegex(launch.LaunchError, "claude executable not found"):
            self.start()
        self.hc.assert_not_called()
        self.assertEqual(state.attempts(), [])
        self.assertEqual(state.active_reservations("anthropic", "anthropic-private"), [])

    def test_agent_path_uses_configured_tools_and_system_list(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["launch", "--profile", "routine", "--name", "agent", "--brief",
                                       str(self.brief), "--cwd", str(self.cwd), "--model", "haiku",
                                       "--effort", "low", "--dry-run"]), 0)
        value = next(a for a in shlex.split(out.getvalue()) if a.startswith("PATH=")).partition("=")[2]
        entries = value.split(":")
        self.assertEqual(entries[0], str(paths.ROOT / "bin"))
        self.assertIn(str(self.home / ".local/bin"), entries)
        self.assertEqual(entries[-6:], config.load()["policy"]["agent_path"])
        with patch.dict(os.environ, PATH="/caller/only"):
            cfg = config.load()
            cfg["clients"].update(ah="/custom/ah", hc="/tools/hc", agy="/gemini/agy")
            value = launch._agent_path(cfg, cfg["repos"]["lintel"])
        self.assertNotIn("/caller/only", value)
        self.assertTrue({"/custom", "/tools", "/gemini"} <= set(value.split(":")))

    def test_a_corrupt_accounts_file_is_a_readable_refusal(self):
        (self.root / "accounts.json").write_text("{not json")
        for extra in (["--dry-run"], []):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = cli.main(["launch", "--role", "routine", "--name", "agent", "--brief", str(self.brief),
                               "--cwd", str(self.cwd), "--model", "haiku", *extra])
            with self.subTest(extra=extra):
                self.assertEqual(rc, 1)
                self.assertNotIn("Traceback", stderr.getvalue())
                self.assertIn("accounts.json is unreadable", stderr.getvalue())
        self.check_budget.assert_not_called()
        self.hc.assert_not_called()

    def test_codex_gets_the_report_and_inbox_directories_but_never_the_state_directory(self):
        state_dir = self.root / "elsewhere" / "state"  # outside HOME, hence outside every checkout
        state_dir.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, AH_STATE_DIR=str(state_dir)))
        reports = self.root / "briefs-root" / "reports"
        briefs = self.root / "briefs-root" / "briefs"
        briefs.mkdir(parents=True)
        reports.mkdir()
        brief = briefs / "b.md"
        brief.write_text("x")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["launch", "--profile", "worker-web", "--name", "reader", "--brief", str(brief),
                           "--cwd", str(self.cwd), "--model", "gpt-6.3-astra", "--client", "codex", "--dry-run",
                           "--report-dir", str(reports)])
        self.assertEqual(rc, 0, err.getvalue())
        argv = shlex.split(out.getvalue())
        dirs = [argv[i + 1] for i, a in enumerate(argv) if a == "--add-dir"]
        self.assertEqual(sorted(dirs), sorted([str(reports), str(paths.state_dir() / "inbox" / "DRY-RUN")]))
        self.assertNotIn(str(paths.state_dir()), dirs)

    def test_fallback_does_not_confirm_other_blocked_prompts(self):
        self.hc.side_effect = [
            self.response([], {"status": "blocked"}),
            subprocess.CompletedProcess([], 0, stdout="Allow a shell command?\n❯ 1. Yes\n", stderr=""),
        ]
        self.assertFalse(launch._fallback_trust("t2a", "opencode"))
        self.assertEqual(self.hc.call_count, 2)

    def test_agy_trust_waits_for_persistent_blocked_status(self):
        self.hc.side_effect = [
            self.response([], {"status": "blocked"}),
            self.response([], {"terminal": {"status": {"state": "working"}}}),
        ]
        with patch.object(launch.time, "sleep") as pause:
            self.assertFalse(launch._fallback_trust("t2a", "agy"))
        pause.assert_called_once_with(15)
        self.assertEqual(self.hc.call_count, 2)

    def test_stop_disabled_accounts_and_protected_symlink(self):
        stop = self.home / ".lintel-agents/STOP"
        stop.parent.mkdir()
        stop.touch()
        with self.assertRaisesRegex(launch.LaunchError, "STOP"):
            self.start()
        stop.unlink()
        with self.assertRaisesRegex(launch.LaunchError, "account is disabled"):
            self.start(account="anthropic-company")
        with self.assertRaisesRegex(launch.LaunchError, "no compatible route"):
            self.start(role="routine-judge", model="sonnet", client="opencode")
        cfg = config.load()
        main = self.root / "protected"
        main.mkdir()
        (main / "child").mkdir()
        alias = self.root / "alias"
        alias.symlink_to(main, target_is_directory=True)
        cfg["repos"]["lintel"]["checkout"] = str(main)
        with patch.object(config, "load", return_value=cfg):
            with self.assertRaisesRegex(launch.LaunchError, "protected"):
                launch.launch("routine", "agent", self.brief, alias / "child", {})
        self.check_budget.assert_not_called()

    def test_owned_worktree_carries_run_and_sha_and_enforces_single_writer(self):
        cfg = config.load()
        cfg["repos"]["lintel"]["worktree_base"] = str(self.root / "worktrees")
        tree = self.root / "worktrees/task"
        tree.mkdir(parents=True)
        owner = state.create_run("task", "lintel")
        with state.transaction() as db:
            db.execute("INSERT INTO worktrees(path,repo,branch,run_id,created) VALUES(?,?,?,?,?)",
                       (str(tree), "lintel", "task", owner, state.now()))
        identity = {"branch": "task", "gitdir": str(self.root / "gitdir"), "head": "ab123"}
        with patch.object(config, "load", return_value=cfg), patch.object(launch.worktree, "_git", return_value="ab123"), \
                patch.object(launch.manifest, "capture", return_value=identity):
            with self.assertRaisesRegex(launch.LaunchError, "run does not own"):
                launch.launch("impl", "work", self.brief, tree, {"run_id": "different", "model": "sonnet"})
            attempt_id = launch.launch("impl", "work", self.brief, tree, {"model": "sonnet", "est_points": {"5h": 1}})
            with self.assertRaisesRegex(launch.LaunchError, "task has a live writer"):
                launch.launch("fix", "another", self.brief, tree, {"model": "sonnet"})
        row = state.find_attempt(attempt_id)
        self.assertEqual((row["base_sha"], row["run_id"], row["worktree"]), ("ab123", owner, str(tree)))
        record = manifest.load(attempt_id)
        self.assertEqual((record["worktree"], record["branch"], record["gitdir"], record["head"], record["run_id"]),
                         (str(tree), "task", identity["gitdir"], "ab123", owner))

    def test_dry_run_never_touches_state_trust_budget_ledger_or_hc(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = cli.main(["launch", "--profile", "routine", "--name", "agent", "--brief", str(self.brief),
                           "--cwd", str(self.cwd), "--model", "haiku", "--effort", "low", "--dry-run"])
        self.assertEqual(rc, 0)
        argv = shlex.split(stdout.getvalue())
        self.assertIn("ah.attempt=DRY-RUN", argv)
        self.assertIn(str(self.cwd), argv)
        self.assertFalse(paths.database().exists())
        self.assertFalse(paths.ledger().exists())
        self.assertFalse((paths.state_dir() / "dispatch.lock").exists())
        self.prepare.assert_not_called()
        self.hc.assert_not_called()
        self.check_budget.assert_not_called()

    def test_research_policy_and_gemini_suffix(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["launch", "--role", "research-code", "--name", "reader", "--brief", str(self.brief),
                           "--cwd", str(self.cwd), "--model", "gemini-4-neon-low", "--dry-run"])
        self.assertEqual(rc, 0)
        argv = shlex.split(out.getvalue())
        self.assertIn("gemini-4-neon-low", argv)
        self.assertIn("--dangerously-skip-permissions", argv)  # the report and `ah done` must stay possible
        self.assertNotIn("plan", argv)
        self.assertNotIn("--effort", argv)
        with self.assertRaisesRegex(launch.LaunchError, "research tool set"):
            self.start(role="research", model="sonnet", client="claude", permission="bypassPermissions")

    def test_dry_run_uses_the_configured_account_switch(self):
        self.local_toml.write_text("[accounts.anthropic-private]\nenabled=false\n")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rc = cli.main(["launch", "--role", "routine", "--name", "agent", "--brief", str(self.brief),
                           "--cwd", str(self.cwd), "--model", "haiku", "--account", "anthropic-private",
                           "--dry-run"])
        self.assertEqual(rc, 1)
        self.assertIn("account is disabled", err.getvalue())

    def test_routes_only_forward_batch_hint_and_supplied_estimates(self):
        cfg = config.load()
        repo = cfg["repos"]["lintel"]
        options = {"model": "deepseek-v4.1-flash", "client": "claude-go"}
        route = next(launch._routes(cfg, repo, "routine", "routine", "name", self.brief, self.cwd,
                                   options, (), {"5h": 1}, "a_0000000000000001"))
        self.assertEqual(route.estimates, {"5h": 1})
        self.assertTrue(route.batch)
        route = next(launch._routes(cfg, repo, "impl", "worker-app", "name", self.brief, self.cwd,
                                   {**options, "model": "glm-5.3"}, (), None, "a_0000000000000001"))
        self.assertIsNone(route.estimates)
        self.assertFalse(route.batch)

    def test_writer_and_shared_qa_slots_block_other_runs_before_budget(self):
        cfg = config.load()
        cfg["repos"]["lintel"].update(writer_slots=1, build_slots=3)
        root = self.root / "worktrees"
        cfg["repos"]["lintel"]["worktree_base"] = str(root)
        cfg["repos"]["agent-harness"]["worktree_base"] = str(root)
        for repo, profile in (("lintel", "worker-app"), ("agent-harness", "qa")):
            state.record_intent(task_id=repo, repo=repo, name=repo, role=profile, profile=profile,
                                provider="anthropic", account="anthropic-private", client="claude",
                                model="claude-sonnet-5-5", cwd=str(self.cwd))
        owner = state.create_run("new", "lintel")
        tree = root / "new"
        tree.mkdir(parents=True)
        with state.transaction() as db:
            db.execute("INSERT INTO worktrees(path,repo,branch,run_id,created) VALUES(?,?,?,?,?)",
                       (str(tree), "lintel", "new", owner, state.now()))
        with patch.object(config, "load", return_value=cfg):
            with self.assertRaisesRegex(launch.LaunchError, "writer slots"):
                launch.launch("impl", "new", self.brief, tree, {})
            with self.assertRaisesRegex(launch.LaunchError, "QA slot"):
                launch.launch("qa", "new", self.brief, tree, {})
        self.check_budget.assert_not_called()


class WriteBoundaryTests(LaunchFixture):
    """What a sandboxed agent may write: its report directory, its own inbox and, unless the sandbox is
    read-only, its cwd, and nothing that overlaps (in either direction) what other attempts or `ah` own."""

    def setUp(self):
        super().setUp()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.enterContext(patch.dict(os.environ, AH_STATE_DIR=str(self.state_dir)))
        self.reports = self.root / "reports" / "2026-12-20"
        self.reports.mkdir(parents=True)
        self.wt = self.root / "wt"
        self.worktrees = {}
        run_id = state.create_run("T-1", "lintel")
        for name in ("a", "b"):
            path = self.wt / name
            (path / "sub").mkdir(parents=True)
            git = self.root / "checkout.git" / "worktrees" / name
            git.mkdir(parents=True)
            (path / ".git").write_text(f"gitdir: {git}\n")
            with state.transaction() as db:
                db.execute("INSERT INTO worktrees (path, repo, branch, run_id, created) VALUES (?, 'lintel', ?, ?, ?)",
                           (str(path.resolve()), name, run_id, state.now()))
            self.worktrees[name] = path.resolve()
            self.worktrees[name + "-git"] = git.resolve()

    def check(self, report=None, add=(), cwd=None, cwd_writable=True):
        launch._check_write_dirs(config.load(), (cwd or self.cwd).resolve(), Path(report or self.reports),
                                 tuple(add), cwd_writable=cwd_writable)

    def refused(self, pattern="overlaps|contains", **kwargs):
        with self.assertRaisesRegex(launch.LaunchError, pattern):
            self.check(**kwargs)

    def test_the_ordinary_case_passes_and_the_own_worktree_is_writable(self):
        self.check()
        self.check(cwd=self.worktrees["a"] / "sub", add=[self.worktrees["a"] / "sub"])
        self.check(cwd=self.worktrees["a"], report=self.worktrees["a"] / "sub")

    def test_another_attempts_worktree_is_refused_whatever_it_is_used_as_in_both_directions(self):
        other, mine = self.worktrees["b"], self.worktrees["a"]
        (self.worktrees["b-git"] / "modules").mkdir()
        for what in (other, other / "sub", other.parent, self.root, self.worktrees["b-git"],
                     self.worktrees["b-git"].parent, self.worktrees["b-git"] / "modules"):
            for kind in ("report", "add"):
                with self.subTest(what=str(what), kind=kind):
                    self.refused(cwd=mine, **({"report": what} if kind == "report" else {"add": [what]}))

    def test_a_cwd_that_lies_above_other_worktrees_is_refused(self):
        self.refused(cwd=self.wt)
        self.check(cwd=self.wt, cwd_writable=False)  # a read-only sandbox does not write its cwd

    def test_an_own_worktree_may_not_be_widened_to_what_lies_beside_it(self):
        with state.transaction() as db:  # nobody else is registered: only the attempt's own tree is left
            db.execute("UPDATE worktrees SET removed=? WHERE branch='b'", (state.now(),))
        self.refused("contains the attempt's worktree", cwd=self.worktrees["a"] / "sub", add=[self.wt])
        self.refused("contains the attempt's worktree", cwd=self.worktrees["a"], add=[self.worktrees["a"].parent])
        self.refused("Git directory of the attempt's own worktree", cwd=self.worktrees["a"],
                     add=[self.worktrees["a-git"]])
        self.refused("Git directory of the attempt's own worktree", cwd=self.worktrees["a"],
                     add=[self.worktrees["a-git"].parent])

    def test_the_brief_never_decides_the_default_directory_so_another_worktree_is_not_inherited(self):
        brief = self.worktrees["b"] / "task.md"
        brief.write_text("x")
        self.hc.side_effect = lambda argv, timeout=30: self.response(argv, {"terminal": {"address": "t1b"}})
        with patch.object(launch, "_today", return_value="2026-12-21"):
            attempt_id = launch.launch("review-extra", "cdx", brief, self.cwd,
                                       {"model": "gpt-6.3-astra", "client": "codex", "est_points": {"5h": 1}})
        expected = Path.home() / ".lintel-agents" / "reports" / "2026-12-21"
        command = self.hc.call_args_list[0].args[0]
        dirs = [command[i + 1] for i, a in enumerate(command) if a == "--add-dir"]
        self.assertEqual(sorted(dirs), sorted([str(expected.resolve()), str(paths.inbox() / attempt_id)]))
        self.assertTrue(expected.is_dir())  # created by the launcher
        self.assertEqual(manifest.load(attempt_id)["report_dir"], str(expected.resolve()))
        self.assertFalse(any(str(self.worktrees["b"]) in d for d in dirs))

    def test_the_reports_root_is_a_policy_setting(self):
        self.local_toml.write_text(f'[policy]\nreports_root = "{self.root}/elsewhere"\n')
        self.assertEqual(launch._report_dir(config.load(), {}),
                         (self.root / "elsewhere" / launch._today(config.load())).resolve())
        self.local_toml.write_text('[policy]\nreports_root = "relative/dir"\n')
        with self.assertRaisesRegex(config.ConfigError, "reports_root"):
            config.load()

    def test_a_dry_run_creates_nothing(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["launch", "--profile", "worker-web", "--name", "reader", "--brief", str(self.brief),
                           "--cwd", str(self.cwd), "--model", "gpt-6.3-astra", "--client", "codex", "--dry-run"])
        self.assertEqual(rc, 0, err.getvalue())
        self.assertFalse((Path.home() / ".lintel-agents" / "reports").exists())

    def test_the_state_directory_the_manifests_the_inbox_and_the_configuration_are_never_writable(self):
        (paths.private() / "attempts").mkdir(parents=True)
        (paths.inbox() / "a_00000000000000aa").mkdir(parents=True)
        own = paths.inbox() / "a_00000000000000bb"
        own.mkdir()
        paths.config_dir().mkdir(parents=True, exist_ok=True)
        for what in (self.state_dir, self.state_dir.parent, paths.private(), paths.private() / "attempts",
                     paths.inbox(), paths.inbox() / "a_00000000000000aa", paths.trash(),
                     paths.config_dir(), paths.config_dir().parent, paths.CONFIG, paths.CONFIG.parent,
                     paths.ROOT, paths.ROOT.parent):
            paths.trash().mkdir(exist_ok=True)
            for kind in ("report", "add"):
                with self.subTest(what=str(what), kind=kind):
                    self.refused(**({"report": what} if kind == "report" else {"add": [what]}))
        with self.subTest("cwd"):
            self.refused(cwd=self.state_dir.parent)

    def test_only_the_reports_directory_inside_the_state_directory_is_allowed(self):
        inside = self.state_dir / "reports" / "2026-12-20"
        inside.mkdir(parents=True)
        self.check(report=inside)
        self.check(report=self.state_dir / "reports")
        (self.state_dir / "other").mkdir()
        self.refused(report=self.state_dir / "other")

    # -- the report directory is verified as a whole path, date included, and used as resolved ----------

    def launch_codex(self, **overrides):
        self.hc.side_effect = lambda argv, timeout=30: self.response(argv, {"terminal": {"address": "t1b"}})
        with patch.object(launch, "_today", return_value="2026-12-21"):
            return launch.launch("review-extra", "cdx", self.brief, self.cwd,
                                 {"model": "gpt-6.3-astra", "client": "codex", "est_points": {"5h": 1}, **overrides})

    def assertNothingStarted(self):
        self.assertEqual(state.attempts(), [])
        self.hc.assert_not_called()

    def reports_root(self, path):
        self.local_toml.write_text(f'[policy]\nreports_root = "{path}"\n')

    def test_a_reports_link_to_the_state_directory_is_not_the_reports_exception(self):
        (self.state_dir / "reports").symlink_to(self.state_dir, target_is_directory=True)
        for overrides in ({"report_dir": str(self.state_dir / "reports")}, {}):
            with self.subTest(overrides=overrides):
                self.reports_root(self.state_dir / "reports")
                with self.assertRaisesRegex(launch.LaunchError, "symbolic link|overlaps"):
                    self.launch_codex(**overrides)
                self.assertNothingStarted()
        with self.assertRaisesRegex(launch.LaunchError, "overlaps"):
            self.check(report=self.state_dir / "reports")  # resolved: the state directory itself

    def test_a_dated_link_to_something_private_is_refused_before_anything_exists(self):
        (paths.private() / "attempts").mkdir(parents=True)
        other_inbox = paths.inbox() / "a_00000000000000aa"
        other_inbox.mkdir(parents=True)
        paths.config_dir().mkdir(parents=True, exist_ok=True)
        (paths.config_dir() / "sub").mkdir()
        (self.worktrees["b-git"] / "modules").mkdir()
        targets = {"attempts": paths.private() / "attempts", "inbox": other_inbox,
                   "configuration": paths.config_dir() / "sub", "worktree": self.worktrees["b"] / "sub",
                   "gitdir-modules": self.worktrees["b-git"] / "modules"}
        reports = self.state_dir / "reports"
        reports.mkdir()
        self.reports_root(reports)
        for label, target in targets.items():
            with self.subTest(label):
                dated = reports / "2026-12-21"
                dated.symlink_to(target, target_is_directory=True)
                try:
                    with self.assertRaisesRegex(launch.LaunchError, "symbolic link"):
                        self.launch_codex()
                    self.assertNothingStarted()
                    self.assertEqual(list(target.iterdir()), [])  # nothing was created inside it
                finally:
                    dated.unlink()

    def test_a_link_anywhere_below_the_reports_root_or_the_state_directory_is_refused(self):
        real = self.root / "elsewhere"
        real.mkdir()
        (self.root / "root-link").symlink_to(real, target_is_directory=True)
        self.reports_root(self.root / "root-link")
        with self.assertRaisesRegex(launch.LaunchError, "symbolic link"):
            self.launch_codex()
        self.assertNothingStarted()
        (self.state_dir / "via").symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(launch.LaunchError, "symbolic link"):
            self.launch_codex(report_dir=str(self.state_dir / "via"))
        self.assertNothingStarted()

    def test_an_explicit_link_from_outside_is_judged_where_it_leads(self):
        link = self.root / "innocent"
        link.symlink_to(paths.private(), target_is_directory=True)
        paths.private().mkdir(parents=True)
        with self.assertRaisesRegex(launch.LaunchError, "overlaps"):
            self.launch_codex(report_dir=str(link))
        self.assertNothingStarted()

    def test_the_resolved_report_directory_is_what_argv_and_the_manifest_get(self):
        real = self.root / "real-reports"
        real.mkdir()
        self.reports_root(real)
        attempt_id = self.launch_codex()
        expected = real / "2026-12-21"
        command = self.hc.call_args_list[0].args[0]
        dirs = [command[i + 1] for i, a in enumerate(command) if a == "--add-dir"]
        self.assertEqual(sorted(dirs), sorted([str(expected), str(paths.inbox() / attempt_id)]))
        self.assertEqual(manifest.load(attempt_id)["report_dir"], str(expected))
        self.assertTrue(expected.is_dir() and not expected.is_symlink())
        self.assertEqual(oct(expected.stat().st_mode & 0o777), "0o700")

    def test_the_real_reports_directory_of_the_state_directory_still_works(self):
        reports = self.state_dir / "reports"
        reports.mkdir()
        self.reports_root(reports)
        attempt_id = self.launch_codex()
        self.assertEqual(manifest.load(attempt_id)["report_dir"], str(reports / "2026-12-21"))
        self.assertTrue((reports / "2026-12-21").is_dir())

    def test_directories_are_never_created_through_a_link_that_appears_late(self):
        real = self.root / "real"
        real.mkdir()
        link = self.root / "late"
        link.symlink_to(real, target_is_directory=True)
        with self.assertRaises(OSError):
            launch._make_directory(link)
        with self.assertRaises(OSError):
            launch._make_directory(link / "child")
        self.assertEqual(list(real.iterdir()), [])
        fresh = self.root / "fresh" / "a" / "b"
        launch._make_directory(fresh)
        launch._make_directory(fresh)  # an existing real directory is fine
        self.assertTrue(fresh.is_dir())

    def test_a_protected_checkout_is_refused_in_both_directions(self):
        cfg = config.load()
        checkout = Path(cfg["repos"]["lintel"]["checkout"]).expanduser().resolve()
        checkout.mkdir(parents=True)
        for what in (checkout, checkout / "src", checkout.parent):
            with self.subTest(what=str(what)):
                (what).mkdir(exist_ok=True)
                self.refused("protected checkout|contains", report=what)

    def test_launch_refuses_before_recording_anything(self):
        for option, value in (("report_dir", str(paths.private())), ("add_dirs", [str(paths.inbox())])):
            with self.subTest(option=option):
                paths.private().mkdir(parents=True, exist_ok=True)
                paths.inbox().mkdir(parents=True, exist_ok=True)
                with self.assertRaisesRegex(launch.LaunchError, "overlaps"):
                    launch.launch("review-extra", "cdx", self.brief, self.cwd,
                                  {"model": "gpt-6.3-astra", "client": "codex", "est_points": {"5h": 1},
                                   option: value})
                self.assertEqual(state.attempts(), [])
                self.hc.assert_not_called()
