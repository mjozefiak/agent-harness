"""Receiving package: B5 (HARNESS-v3 §3) and acceptance scenario §6 point 5, on stand-ins."""
import contextlib
import io
import json
import os
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from ah import cli, config, locks, paths, qa_package as qp, state

from support import IsolatedTest

_Tools = qp.Tools
LATE, MID, EARLY = "c" * 40, "b" * 40, "a" * 40
BODY = """<!-- template hint -->
## Summary
Window snapping now remembers the last layout.

## Test plan
- [ ] Snap a window to the left half
- [x] Relaunch and see the same layout
1. Switch to dark mode

## Notes
- not a scenario
"""


def ticket(key="LIN-125", sha=LATE, repo="lintel", pr=412, body=BODY, **extra):
    return qp.Ticket(key=key, title=f"Title of {key}", repo=repo, sha=sha, pr=pr, body=body, **extra)


class Fakes:
    """Replaces every call that touches the machine and records it."""

    def __init__(self, test, *, screen=False, order=(EARLY, MID, LATE), codesign=(0, "valid on disk"),
                 build=0, qa=0, qa_error=None, build_error=None):
        self.test, self.screen_state, self.order = test, screen, list(order)
        self.codesign, self.build_rc, self.qa_rc = codesign, build, qa
        self.qa_error, self.build_error = qa_error, build_error
        self.calls = []

    def tools(self):
        return _Tools(run=self.run, hold=self.hold, execute=self.execute, screen=lambda: self.screen_state,
                      new_worktree=self.worktree,
                      clock=lambda: datetime(2026, 12, 21, 10, 30, tzinfo=timezone.utc))

    def run(self, argv):
        self.calls.append(("run", argv[0]))
        if argv[0] == "git":
            other, candidate = argv[-2:]
            if other not in self.order or candidate not in self.order:
                return 128, "fatal: Not a valid commit name"
            return (0 if self.order.index(other) <= self.order.index(candidate) else 1), ""
        if argv[0] == "codesign":
            self.codesign_argv = argv
            return self.codesign
        raise AssertionError(argv)

    @contextlib.contextmanager
    def hold(self, kind, repo, timeout, program):
        error = self.build_error if kind == "build" else self.qa_error
        if error:
            raise error
        self.slot = kind, repo
        try:
            yield
        finally:
            self.slot = None

    def execute(self, command, *, timeout=None):
        self.calls.append(self.slot)
        if self.slot[0] == "build":
            self.build_command = command
            dist = next(a for a in command if a.startswith("DIST_DIR=")).split("=", 1)[1]
            if not self.build_rc:
                (Path(dist) / "Lintel-QA.app" / "Contents" / "MacOS").mkdir(parents=True)
            return self.build_rc
        self.smoke_timeout = timeout
        if isinstance(self.qa_rc, Exception):
            raise self.qa_rc
        self.qa_command = command
        return self.qa_rc

    def worktree(self, repo, branch, base, *, run_id):
        self.test.assertEqual(self.slot, ("build", repo))
        self.calls.append(("worktree", base))
        path = self.test.root / "wt" / branch
        path.mkdir(parents=True)
        return path


class PackageTest(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.cfg = qp.settings(config.load())

    def build(self, tickets, fakes=None, request=None, **kwargs):
        fakes = fakes or Fakes(self)
        source = qp.StaticSource(blocks={"LIN-124": tickets}, pulls={"lintel#412": tickets[0]} if tickets else {})
        request = request or qp.parse_request(block="LIN-124")
        return fakes, qp.build(request, source, fakes.tools(), cfg=self.cfg, **kwargs)

    def packages_dir(self):
        return paths.state_dir() / "packages"

    def artifacts(self):
        art = self.root / "art"
        art.mkdir()
        for name in ("settings-light.png", "settings-dark.png", "menu-dark.png", "plain.png"):
            (art / name).write_bytes(b"\x89PNG")
        (self.root / "secret.png").write_bytes(b"x")
        (art / "stolen-light.png").symlink_to(self.root / "secret.png")
        return str(art)


class RequestAndText(IsolatedTest):
    def test_request_validation(self):
        self.assertEqual(qp.parse_request(block="LIN-124").label, "LIN-124")
        pr = qp.parse_request(pr="lintel#412")
        self.assertEqual((pr.id, pr.label), ("pr:lintel#412", "pr-lintel-412"))
        for kwargs in ({}, {"block": "LIN-1", "pr": "lintel#2"}, {"block": "lin-1"}, {"block": "LIN-"},
                       {"pr": "lintel"}, {"pr": "lintel#0"}, {"pr": "../x#1"}):
            with self.assertRaises(qp.PackageError, msg=str(kwargs)):
                qp.parse_request(**kwargs)

    def test_scenarios_and_summary_come_from_the_pr_description(self):
        self.assertEqual(qp.scenarios(BODY), ["Snap a window to the left half",
                                              "Relaunch and see the same layout", "Switch to dark mode"])
        self.assertEqual(qp.summary(BODY), "Window snapping now remembers the last layout.")
        self.assertEqual(qp.scenarios("## Plan testów\n- [ ] Kliknij"), ["Kliknij"])
        self.assertEqual(qp.scenarios("nothing here\n- [ ] a stray checklist item"), [])
        self.assertEqual(qp.scenarios("<!-- ## Test plan\n- [ ] hidden -->"), [])

    def test_the_card_template_is_filled_in_one_pass(self):
        self.assertEqual(qp.render("{{a}} and {{b}}", {"a": "{{b}}", "b": "x"}), "{{b}} and x")
        with self.assertRaisesRegex(qp.PackageError, "unknown placeholder nope"):
            qp.render("{{nope}}", {})

    def test_the_shipped_template_only_uses_placeholders_the_card_provides(self):
        names = set(__import__("re").findall(r"\{\{([a-z_]+)\}\}", qp._template()))
        self.assertEqual(names, {"title", "created", "sha", "app", "preview", "changes", "scenarios",
                                 "screenshots", "verification", "ticket"})

    def test_tip_with_real_git(self):
        repo = self.root / "repo"
        repo.mkdir()
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}

        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args], env=env, text=True, check=True,
                                  capture_output=True).stdout.strip()
        git("init", "-q", "-b", "main")
        shas = []
        for i in range(3):
            git("commit", "-q", "--allow-empty", "-m", f"c{i}")
            shas.append(git("rev-parse", "HEAD"))
        git("checkout", "-q", "-b", "side", shas[0])
        git("commit", "-q", "--allow-empty", "-m", "side")
        side = git("rev-parse", "HEAD")
        tools = qp.Tools()
        self.assertEqual(qp._tip([shas[1], shas[2], shas[0]], str(repo), tools), shas[2])
        self.assertEqual(qp._tip([shas[0]], str(repo), tools), shas[0])
        with self.assertRaisesRegex(qp.PackageError, "cannot compare"):
            qp._tip(["d" * 40], str(repo), tools)
        with self.assertRaisesRegex(qp.PackageError, "one line"):
            qp._tip([shas[2], side], str(repo), tools)
        with self.assertRaisesRegex(qp.PackageError, "cannot compare"):
            qp._tip([shas[2], "d" * 40], str(repo), tools)


class DryRun(PackageTest):
    def test_plan_reports_and_changes_nothing(self):
        fakes = Fakes(self, screen=True)
        source = qp.StaticSource(blocks={"LIN-124": [ticket(), ticket("LIN-126", sha=MID)]})
        result = qp.plan(qp.parse_request(block="LIN-124"), source, fakes.tools(), self.cfg)
        self.assertEqual((result["build_sha"], result["screen"], result["would_defer"]), (LATE, "locked", True))
        self.assertEqual([t["key"] for t in result["tickets"]], ["LIN-125", "LIN-126"])
        self.assertEqual({c[0] for c in fakes.calls}, {"run"})
        self.assertFalse(self.packages_dir().exists())
        self.assertFalse(paths.database().exists())


class Building(PackageTest):
    def test_a_block_becomes_a_signed_package_with_a_card(self):
        art = self.artifacts()
        tickets = [ticket("LIN-126", sha=MID, pr=410, artifacts=art), ticket("LIN-125", sha=LATE, pr=412,
                                                                                preview_url="https://web.example/p/412")]
        fakes, result = self.build(tickets)
        self.assertEqual(result["status"], "ready")
        folder = Path(result["path"])
        self.assertEqual(folder, self.packages_dir() / "LIN-124-20261221T103000Z")
        self.assertTrue((folder / "Lintel-QA.app").is_dir())
        # worktree of the newest commit, build under the build lock, then the QA smoke start
        self.assertEqual([c for c in fakes.calls if c[0] in ("worktree", "build", "qa")],
                         [("worktree", LATE), ("build", "lintel"), ("qa", "lintel")])
        build = fakes.build_command
        self.assertIn("CONFIGURATION=debug", build)
        self.assertIn(f"DIST_DIR={folder}", build)
        self.assertEqual(build[-2:], ["/bin/zsh", "scripts/make-app.sh"])
        self.assertEqual(fakes.codesign_argv[:5], ["codesign", "--verify", "--deep", "--strict", "--verbose=2"])
        self.assertIn("--qa-quit-after", fakes.qa_command)
        card = (folder / "card.md").read_text()
        self.assertNotIn("{{", card)
        for expected in (f"`{LATE}`", "blok LIN-124", "**LIN-125**",
                         "[#412](https://github.com/mjozefiak/lintel/pull/412)", "Snap a window to the left half",
                         "Window snapping now remembers the last layout.", "https://web.example/p/412",
                         "codesign: ok", "start aplikacji (smoke): ok", "launch.command", "Akceptuję", "Zgłaszam problem"):
            self.assertIn(expected, card)
        self.assertIn("| LIN-126 | settings | ![](screenshots/LIN-126/settings-light.png) |"
                      " ![](screenshots/LIN-126/settings-dark.png) |", card)
        self.assertIn("| LIN-126 | menu | — | ![](screenshots/LIN-126/menu-dark.png) |", card)
        self.assertNotIn("stolen", card)
        self.assertFalse((folder / "screenshots" / "LIN-126" / "stolen-light.png").exists())
        manifest = json.loads((folder / "package.json").read_text())
        self.assertEqual((manifest["build_sha"], manifest["smoke"], manifest["request"]),
                         (LATE, "ok", "block:LIN-124"))
        self.assertEqual([t["pr"] for t in manifest["tickets"]], [410, 412])
        launcher = folder / "launch.command"
        self.assertTrue(os.access(launcher, os.X_OK))
        self.assertIn("--qa-data-root", launcher.read_text())
        self.assertEqual([r["status"] for r in qp.packages()], ["ready"])

    def test_a_pr_request_builds_the_supplied_commit(self):
        request = qp.parse_request(pr="lintel#412")
        fakes, result = self.build([ticket(sha=MID, pr=412)], request=request)
        self.assertEqual(Path(result["path"]).name, "pr-lintel-412-20261221T103000Z")
        self.assertIn(("worktree", MID), fakes.calls)

    def test_the_same_commits_reuse_the_package_unless_forced(self):
        fakes, first = self.build([ticket()])
        again, second = self.build([ticket()], Fakes(self))
        self.assertEqual((second["reused"], second["path"]), (True, first["path"]))
        self.assertEqual(again.calls, [])
        moved, third = self.build([ticket(sha=MID)], Fakes(self))
        self.assertFalse(third["reused"])
        forced, fourth = self.build([ticket(sha=MID)], Fakes(self), force=True)
        self.assertFalse(fourth["reused"])
        self.assertTrue(forced.calls)

    def test_a_block_without_app_changes_needs_neither_build_nor_screen(self):
        fakes = Fakes(self, screen=None)
        _, result = self.build([ticket("LIN-130", repo="lintel-web", sha=MID, pr=21)], fakes)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(fakes.calls, [])
        folder = Path(result["path"])
        self.assertFalse((folder / "launch.command").exists())
        self.assertIn("brak: w tym pakiecie nie ma zmian aplikacji", (folder / "card.md").read_text())
        self.assertIn("mjozefiak/lintel-web/pull/21", (folder / "card.md").read_text())

    def test_pr_text_cannot_inject_placeholders_or_table_cells(self):
        evil = ticket(body="## Summary\n{{sha}} | x\n## Test plan\n- {{app}}\x1b[31m")
        _, result = self.build([evil])
        card = (Path(result["path"]) / "card.md").read_text()
        self.assertIn("- [ ] {{app}} ", card)
        self.assertNotIn("\x1b", card)

    def test_untrusted_fields_cannot_hide_verification_or_escape_screenshots(self):
        for key in ("..", "../outside", "LIN-1\n"):
            with self.assertRaises(qp.PackageError):
                self.build([ticket(key)])
        for url in ("file:///Users/example/file", "https://user:pass@example.org",
                    "https://@example.org/", "https:///empty", "https://example.org\n# Heading"):
            with self.assertRaisesRegex(qp.PackageError, "preview_url"):
                self.build([ticket(preview_url=url)])
        self.assertFalse(self.packages_dir().exists())
        art = self.artifacts()
        (Path(art) / "<img>![x]\n|name-light.png").write_bytes(b"png")
        evil = qp.Ticket("LIN-125", "Title <!-- /Users/name/mail", "lintel", LATE,
                         body="## Summary\n<img> ![x](https://bad) /Users/name/file\n"
                              "## Test plan\n- first <!-- hide", artifacts=art)
        _, result = self.build([evil])
        card = Path(result["card"]).read_text()
        for unsafe in ("<", "![x]", "/Users/", "\n|name"):
            self.assertNotIn(unsafe, card)
        self.assertIn("## Weryfikacja techniczna", card)
        self.assertIn("first", card)

    def test_profile_exists_without_smoke(self):
        self.cfg["smoke"] = False
        fake, result = self.build([ticket()])
        self.assertTrue((Path(result["path"]) / "profile").is_dir())
        self.assertNotIn(("qa", "lintel"), fake.calls)

    def test_bad_requests_fail_before_anything_is_created(self):
        for tickets, message in (([], "no closed tickets"), ([ticket(repo="nowhere")], "unknown repo"),
                                 ([ticket(sha="abc")], "40-digit"),
                                 ([ticket(), ticket("LIN-126", sha="d" * 40)], "cannot compare")):
            with self.assertRaisesRegex(qp.PackageError, message):
                self.build(tickets)
        self.assertFalse(self.packages_dir().exists())
        with self.assertRaisesRegex(qp.PackageError, "unknown block"):
            qp.build(qp.parse_request(block="LIN-999"), qp.StaticSource(), Fakes(self).tools(), cfg=self.cfg)


class Failures(PackageTest):
    def failed(self, fakes, message):
        with self.assertRaisesRegex(ValueError, message):
            self.build([ticket()], fakes)
        (row,) = qp.packages("failed")
        folder = Path(row["path"])
        self.assertRegex((folder / "FAILED.txt").read_text(), message)
        self.assertLessEqual({p.name for p in folder.iterdir()}, {"FAILED.txt", "build.log", "codesign.txt"})
        with state.transaction() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT status FROM runs")], ["closed"])
        self.assertEqual(qp.packages("ready"), [])
        return folder

    def test_a_signature_that_does_not_verify_is_no_package(self):
        folder = self.failed(Fakes(self, codesign=(1, "a sealed resource is missing")), "codesign verification failed")
        self.assertIn("sealed resource", (folder / "codesign.txt").read_text())

    def test_a_failed_build_is_no_package(self):
        self.failed(Fakes(self, build=2), r"build failed \(exit 2\)")

    def test_an_app_that_does_not_start_is_no_package(self):
        self.failed(Fakes(self, qa=1), "did not start cleanly")

    def test_smoke_timeout_is_a_failure_and_releases_the_lock(self):
        fake = Fakes(self, qa=subprocess.TimeoutExpired("qa", 36))
        self.failed(fake, "smoke start timed out")
        self.assertEqual(fake.smoke_timeout, self.cfg["smoke_quit_after"] + 30)
        self.assertIsNone(fake.slot)

    def test_a_failed_worktree_is_recorded_not_lost(self):
        fakes = Fakes(self)
        fakes.worktree = lambda *a, **kw: (_ for _ in ()).throw(ValueError("git worktree add failed (exit 128)"))
        self.failed(fakes, "git worktree add failed")


class Scenario5Deferral(PackageTest):
    """HARNESS-v3 §6 point 5: a locked Mac defers QA, the work goes on elsewhere, and after the
    unlock the owner gets a working package without running any tool by hand."""

    def test_locked_screen_defers_and_the_unlock_delivers(self):
        locked = Fakes(self, screen=True)
        _, result = self.build([ticket()], locked)
        self.assertEqual(result, dict(status="deferred", reason="screen_locked", resume_when="screen_unlocked",
                                      request="block:LIN-124"))
        self.assertEqual([c for c in locked.calls if c[0] != "run"], [])  # no worktree, no build
        self.assertFalse(self.packages_dir().exists())
        (row,) = qp.deferred_requests()
        self.assertEqual((row["request"], row["reason"], row["resume_when"]), ("block:LIN-124", "screen_locked",
                                                                              "screen_unlocked"))
        # the supervisor looks again while the screen is still locked: still one entry
        self.build([ticket()], Fakes(self, screen=None))
        (row,) = qp.deferred_requests()
        self.assertEqual(row["reason"], "screen_unknown")
        # unlocked: the package is built and the deferral is gone
        unlocked = Fakes(self)
        _, done = self.build([ticket()], unlocked)
        self.assertEqual(done["status"], "ready")
        self.assertEqual(qp.deferred_requests(), [])
        self.assertTrue((Path(done["path"]) / "card.md").is_file())
        self.assertTrue((Path(done["path"]) / "launch.command").is_file())

    def test_a_busy_build_slot_or_qa_lock_defers_and_leaves_no_half_package(self):
        busy = Fakes(self, build_error=TimeoutError("lock wait timed out"))
        _, result = self.build([ticket()], busy)
        self.assertEqual((result["status"], result["reason"]), ("deferred", "build_slot_busy"))
        self.assertEqual(list(self.packages_dir().iterdir()), [])
        _, result = self.build([ticket()], Fakes(self, qa_error=TimeoutError("busy")))
        self.assertEqual(result["reason"], "qa_lock_busy")
        _, result = self.build([ticket()], Fakes(self, qa_error=ValueError("QA requires an unlocked screen (screen state: locked)")))
        self.assertEqual(result["reason"], "screen_locked")
        self.assertEqual(len(qp.deferred_requests()), 1)
        self.assertEqual(list(self.packages_dir().iterdir()), [])

    def test_build_owns_a_registered_closed_worktree(self):
        repo = self.root / "repo"
        repo.mkdir()
        def git(*args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                                   "user.email=test@example.com", *args], check=True,
                                  text=True, capture_output=True).stdout.strip()
        git("init", "-q", "-b", "main")
        git("commit", "-q", "--allow-empty", "-m", "base")
        sha = git("rev-parse", "HEAD")
        # Worktrees must be outside AH_STATE_DIR.
        with patch.dict(os.environ, AH_STATE_DIR=str(self.root / "state")):
            self.local_toml.write_text(f'[repos.lintel]\ncheckout="{repo}"\n'
                                       f'worktree_base="{self.root}/trees"\nsubmodules=false\n')
            fake = Fakes(self, order=[sha])
            tools = fake.tools()
            tools.new_worktree = qp.worktree.new
            qp.build(qp.parse_request(block="LIN-124"), qp.StaticSource({"LIN-124": [ticket(sha=sha)]}), tools)
            with state.transaction() as db:
                row, = db.execute("SELECT w.*,r.status FROM worktrees w JOIN runs r USING(run_id)")
            self.assertEqual(row["status"], "closed")
            self.assertTrue(row["branch"].startswith("pkg/"))
            self.assertTrue(Path(row["path"]).is_dir())
            self.assertEqual(git("branch", "--show-current"), "main")

    def test_slot_precedes_worktree_and_all_runs_close(self):
        fakes = Fakes(self)
        tools = fakes.tools()
        tools.hold = locks.hold
        self.cfg["lock_timeout"] = 0
        self.local_toml.write_text("[repos.lintel]\nbuild_slots=1\n")
        with locks.state_lock("build-1"):
            result = qp.build(qp.parse_request(block="LIN-124"), qp.StaticSource({"LIN-124": [ticket()]}),
                              tools, cfg=self.cfg)
        self.assertEqual(result["reason"], "build_slot_busy")
        self.assertNotIn(("worktree", LATE), fakes.calls)
        with state.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM runs").fetchone()[0], 0)
        self.build([ticket()], Fakes(self, qa_error=TimeoutError()))
        self.build([ticket()])
        with state.transaction() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT status FROM runs WHERE task_id LIKE 'pkg/%'")],
                             ["closed", "closed"])

    def test_reuse_clears_a_deferred_force_build(self):
        self.build([ticket()])
        self.build([ticket()], Fakes(self, screen=True), force=True)
        self.assertEqual(len(qp.deferred_requests()), 1)
        _, result = self.build([ticket()])
        self.assertTrue(result["reused"])
        self.assertFalse(qp.deferred_requests())

    def test_a_different_request_has_its_own_deferral(self):
        self.build([ticket()], Fakes(self, screen=True))
        request = qp.parse_request(pr="lintel#412")
        self.build([ticket()], Fakes(self, screen=True), request=request)
        self.assertEqual(sorted(r["request"] for r in qp.deferred_requests()), ["block:LIN-124", "pr:lintel#412"])


class Command(PackageTest):
    def run_cli(self, *argv, fakes=None):
        out, err = io.StringIO(), io.StringIO()
        patches = [patch.object(qp, "Tools", lambda: fakes.tools())] if fakes else []
        with contextlib.ExitStack() as stack, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for p in patches:
                stack.enter_context(p)
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def source_file(self, **blocks):
        path = self.root / "source.json"
        path.write_text(json.dumps({"blocks": blocks or {"LIN-124": [
            dict(key="LIN-125", title="T", repo="lintel", sha=LATE, pr=412, body=BODY)]}}))
        return str(path)

    def test_exit_codes_and_output(self):
        source = self.source_file()
        code, out, _ = self.run_cli("package", "build", "--block", "LIN-124", "--source-file", source,
                                    "--dry-run", fakes=Fakes(self, screen=True))
        self.assertEqual((code, json.loads(out)["would_defer"]), (0, True))
        code, out, _ = self.run_cli("package", "build", "--block", "LIN-124", "--source-file", source,
                                    fakes=Fakes(self, screen=True))
        self.assertEqual((code, json.loads(out)["status"]), (qp.EXIT_DEFERRED, "deferred"))
        self.assertEqual(qp.EXIT_DEFERRED, 75)
        code, out, _ = self.run_cli("package", "ls", "--status", "deferred", "--json")
        self.assertEqual([r["reason"] for r in json.loads(out)], ["screen_locked"])
        code, out, _ = self.run_cli("package", "build", "--block", "LIN-124", "--source-file", source,
                                    fakes=Fakes(self))
        self.assertEqual((code, json.loads(out)["status"]), (0, "ready"))
        code, out, _ = self.run_cli("package", "ls")
        self.assertIn("block:LIN-124\tready", out)

    def seed_bridge(self):
        self.gh = self.root / "gh"
        self.local_toml.write_text(f'[clients]\ngh="{self.gh}"\n[repos.lintel]\ngh_config_dir="{self.root}/account"\n')
        with state.transaction() as db:
            db.executemany("""INSERT INTO tickets
                              (linear_id,title,repo,is_block,parent_id,state,gh_pr,updated_at)
                              VALUES (?,?,'lintel',?,?,?,?,?)""", [
                ("LIN-124", "Block", 1, None, "accepted", None, state.now()),
                ("LIN-125", "Story", 0, "LIN-124", "accepted", 412, state.now()),
                ("LIN-126", "Open", 0, "LIN-124", "idea", None, state.now()),
                ("LIN-127", "Canceled", 0, "LIN-124", "canceled", None, state.now()),
            ])

    def test_default_source_reads_merged_pr_for_block_and_single_request(self):
        self.seed_bridge()
        def fake_gh(argv, **kwargs):
            env = kwargs["env"]
            self.assertEqual(env["GH_CONFIG_DIR"], str(self.root / "account"))
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertEqual(argv[0], str(self.gh))
            if argv[1:] == ["auth", "token"]:
                self.assertNotIn("GH_TOKEN", env)
                return subprocess.CompletedProcess(argv, 0, "test-account\n")
            self.assertEqual(argv[1:], ["pr", "view", "412", "-R", "mjozefiak/lintel",
                                         "--json", "mergeCommit,body,headRefOid,state"])
            self.assertEqual(env["GH_TOKEN"], "test-account")
            return subprocess.CompletedProcess(argv, 0, json.dumps(
                dict(state="MERGED", mergeCommit={"oid": MID}, headRefOid=LATE, body=BODY)))
        with patch.dict(os.environ, GH_TOKEN="ambient", GITHUB_TOKEN="ambient"), \
                patch.object(subprocess, "run", side_effect=fake_gh):
            rc, out, err = self.run_cli("package", "build", "--block", "LIN-124", "--dry-run", fakes=Fakes(self))
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out)["tickets"], [
                {"key": "LIN-125", "repo": "lintel", "pr": 412, "sha": MID}])
            self.assertFalse(self.packages_dir().exists())
            rc, out, err = self.run_cli("package", "build", "--pr", "lintel#412", fakes=Fakes(self))
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out)["build_sha"], MID)
            card = Path(json.loads(out)["card"]).read_text()
            self.assertIn("Snap a window", card)
            self.assertIn("Story", card)
            self.assertNotIn("test-account", card)

    def test_plan_rejects_missing_or_unmerged_pr_without_exposing_gh_output(self):
        self.seed_bridge()
        def plan_error(message):
            rc, out, err = self.run_cli("package", "build", "--block", "LIN-124", "--dry-run", fakes=Fakes(self))
            self.assertEqual(rc, 1)
            self.assertIn(message, err)
            self.assertNotIn("private-output", out + err)
        with patch.object(subprocess, "run") as run:
            for data, reason in (({"state": "OPEN", "headRefOid": MID}, "not merged"),
                                 ({"state": "MERGED", "mergeCommit": None}, "merge commit"),
                                 (None, "cannot read PR")):
                run.side_effect = [subprocess.CompletedProcess([], 0, "test-account"),
                                   subprocess.CompletedProcess([], 0 if data else 1, json.dumps(data), "private-output")]
                plan_error(reason)
            with state.transaction() as db:
                db.execute("UPDATE tickets SET gh_pr=NULL")
            run.reset_mock()
            plan_error("LIN-125: no linked PR")
            run.assert_not_called()
        self.assertFalse(self.packages_dir().exists())

    def test_usage_errors_and_a_missing_source(self):
        code, _, err = self.run_cli("package", "build", "--block", "LIN-124")
        self.assertEqual(code, 1)
        self.assertIn("ah bridge sync --apply", err)
        self.assertFalse(paths.database().exists())
        code, _, err = self.run_cli("package", "build", "--block", "x")
        self.assertEqual(code, 1)
        self.assertIn("Linear key", err)
        code, _, err = self.run_cli("package", "build", "--source-file", self.source_file())
        self.assertIn("exactly one", err)
        code, _, err = self.run_cli("package", "build", "--block", "LIN-124", "--source-file", str(self.root / "no.json"))
        self.assertIn("unreadable source file", err)


class Storage(IsolatedTest):
    def test_migration_v7_is_independent_and_idempotent(self):
        self.assertEqual(len(state._MIGRATIONS), 7)
        with closing(sqlite3.connect(paths.database())) as con, con:
            for migration in state._MIGRATIONS[:4]:
                for statement in migration:
                    con.execute(statement)
            con.execute("PRAGMA user_version = 4")
        state.init()
        state.init()
        with state.transaction() as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertEqual({r[1] for r in con.execute("PRAGMA table_info(packages)")},
                             {"id", "request", "status", "reason", "fingerprint", "build_sha", "path",
                              "created", "updated", "detail"})
        # the statements alone can run twice (another stream's migration may have created tables first)
        with closing(sqlite3.connect(paths.database())) as con, con:
            for statement in state._PACKAGES * 2:
                con.execute(statement)

    def test_status_is_constrained(self):
        state.init()
        with state.transaction() as con, self.assertRaises(sqlite3.IntegrityError):
            con.execute("INSERT INTO packages (id, request, status, created, updated) VALUES ('p','r','bogus','t','t')")


class Configuration(IsolatedTest):
    def test_pkg_settings_are_validated(self):
        self.assertEqual(config.load()["pkg"]["app_repo"], "lintel")
        for bad in ('app_repo = "nowhere"', 'app_script = "/bin/sh"', 'app_script = "../x"', "lock_timeout = -1",
                    'smoke = "yes"', "smoke_quit_after = 0", 'preview_url = "http://x"', "bogus = 1"):
            self.local_toml.write_text("[pkg]\n" + bad + "\n")
            with self.assertRaises(config.ConfigError, msg=bad):
                config.load()
        self.local_toml.write_text('[pkg]\npreview_url = "https://preview.example"\nsmoke = false\n')
        self.assertEqual(config.load()["pkg"]["preview_url"], "https://preview.example")
