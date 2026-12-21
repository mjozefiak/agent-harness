import contextlib
import io
import json
import os
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from ah import cli, config, linear_bridge, paths, state
from tests.support import IsolatedTest

_FAKE_LINEAR = r'''#!{python}
import json, os, sys

state_path = os.environ["FAKE_LINEAR_STATE"]
args = sys.argv[1:]
with open(state_path, "r+", encoding="utf-8") as handle:
    data = json.load(handle)
    data.setdefault("calls", []).append(args)
    if args and args[0] == "api":
        resp = data.get("api_response", {{"data": {{"teams": {{"nodes": []}}, "issues": {{"pageInfo": {{"hasNextPage": False}}, "nodes": []}}}}}})
        if isinstance(resp, list):
            out = resp.pop(0) if resp else {{"data": {{}}}}
        else:
            out = resp
        rc = data.get("api_rc", 0)
        handle.seek(0); handle.truncate(); json.dump(data, handle)
        print(json.dumps(out))
        sys.exit(rc)
    if args[:3] == ["issue", "comment", "add"]:
        cid = f"11111111-1111-4111-8111-{{len(data.setdefault('comments', [])) + 1:012d}}"
        data["comments"].append({{"args": args, "id": cid}})
        rc = data.get("comment_rc", 0)
        handle.seek(0); handle.truncate(); json.dump(data, handle)
        print(json.dumps({{"id": cid}}))
        sys.exit(rc)
    handle.seek(0); handle.truncate(); json.dump(data, handle)
    sys.stderr.write(f"unexpected linear args: {{args}}")
    sys.exit(2)
'''

_FAKE_GH = r'''#!{python}
import json, os, sys

state_path = os.environ["FAKE_GH_STATE"]
args = sys.argv[1:]
with open(state_path, "r+", encoding="utf-8") as handle:
    data = json.load(handle)
    data.setdefault("calls", []).append({{
        "args": args,
        "gh_config_dir": os.environ.get("GH_CONFIG_DIR"),
        "has_token": bool(os.environ.get("GH_TOKEN")),
        "token": os.environ.get("GH_TOKEN"),
    }})
    if args[:2] == ["auth", "token"]:
        tok = data.get("token", "ghp_fake_secret_token_123")
        rc = 0 if tok else 1
        handle.seek(0); handle.truncate(); json.dump(data, handle)
        if tok:
            print(tok)
        sys.exit(rc)
    if data.get("fail_with_secret"):
        tok = os.environ.get("GH_TOKEN", "")
        handle.seek(0); handle.truncate(); json.dump(data, handle)
        sys.stderr.write(f"boom token={{tok}} failed")
        sys.exit(1)
    if args[:2] == ["issue", "list"]:
        repo_slug = args[args.index("-R") + 1]
        items = list(data.get("issues", {{}}).get(repo_slug, {{}}).values())
        handle.seek(0); handle.truncate(); json.dump(data, handle)
        print(json.dumps(items))
        sys.exit(0)
    if args[:2] == ["issue", "create"]:
        repo_slug = args[args.index("-R") + 1]
        title = args[args.index("--title") + 1]
        body = args[args.index("--body") + 1]
        repo_issues = data.setdefault("issues", {{}}).setdefault(repo_slug, {{}})
        num = max((int(k) for k in repo_issues), default=100) + 1
        url = f"https://github.com/{{repo_slug}}/issues/{{num}}"
        repo_issues[str(num)] = {{"number": num, "title": title, "body": body, "state": "OPEN", "labels": [], "url": url}}
        handle.seek(0); handle.truncate(); json.dump(data, handle)
        print(url)
        sys.exit(0)
    if args[:2] == ["issue", "edit"]:
        num = args[2]
        repo_slug = args[args.index("-R") + 1]
        item = data["issues"][repo_slug][num]
        if "--title" in args:
            item["title"] = args[args.index("--title") + 1]
        if "--body" in args:
            item["body"] = args[args.index("--body") + 1]
        handle.seek(0); handle.truncate(); json.dump(data, handle)
        print(item["url"])
        sys.exit(0)
    if args[:2] == ["issue", "close"]:
        num = args[2]
        repo_slug = args[args.index("-R") + 1]
        data["issues"][repo_slug][num]["state"] = "CLOSED"
        handle.seek(0); handle.truncate(); json.dump(data, handle)
        sys.exit(0)
    if args[:2] == ["issue", "reopen"]:
        num = args[2]
        repo_slug = args[args.index("-R") + 1]
        data["issues"][repo_slug][num]["state"] = "OPEN"
        handle.seek(0); handle.truncate(); json.dump(data, handle)
        sys.exit(0)
    handle.seek(0); handle.truncate(); json.dump(data, handle)
    sys.stderr.write(f"unexpected gh args: {{args}}")
    sys.exit(2)
'''


class BridgeTestBase(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.bin_dir = self.root / "fake-bridge-bin"
        self.bin_dir.mkdir()
        self.linear_state = self.bin_dir / "linear.json"
        self.gh_state = self.bin_dir / "gh.json"
        self.linear_state.write_text(json.dumps({}))
        self.gh_state.write_text(json.dumps({"issues": {}}))

        self.linear_bin = self.bin_dir / "linear"
        self.linear_bin.write_text(_FAKE_LINEAR.format(python=sys.executable))
        self.linear_bin.chmod(self.linear_bin.stat().st_mode | stat.S_IXUSR)

        self.gh_bin = self.bin_dir / "gh"
        self.gh_bin.write_text(_FAKE_GH.format(python=sys.executable))
        self.gh_bin.chmod(self.gh_bin.stat().st_mode | stat.S_IXUSR)

        os.environ["FAKE_LINEAR_STATE"] = str(self.linear_state)
        os.environ["FAKE_GH_STATE"] = str(self.gh_state)
        self.local_toml.write_text(
            f'[bridge]\nlinear_cli = "{self.linear_bin}"\n[clients]\ngh = "{self.gh_bin}"\n'
        )

    def mark_ready(self, *ids):
        with state.transaction() as db:
            for tid in ids:
                db.execute("UPDATE tickets SET labels_json=? WHERE linear_id=?",
                           (json.dumps(["state:agent-ready"]), tid))

    def set_linear_data(self, payload: dict):
        self.linear_state.write_text(json.dumps(payload))

    def linear_calls(self):
        return json.loads(self.linear_state.read_text()).get("calls", [])

    def set_gh_data(self, payload: dict):
        self.gh_state.write_text(json.dumps(payload))

    def gh_data(self):
        return json.loads(self.gh_state.read_text())


def _issue_node(identifier, title, *, state_name="In Progress", state_type="started",
                description="Body text", priority=2, cycle_id="cyc-2", cycle_num=2,
                labels=(), blocks=(), blocked_by=(), attachments=(), parent=None,
                children=()):
    return {
        "id": f"uuid-{identifier}",
        "identifier": identifier,
        "title": title,
        "description": description,
        "priority": priority,
        "updatedAt": "2026-12-21T09:00:00Z",
        "state": {"id": f"st-{state_name}", "name": state_name, "type": state_type},
        "cycle": {"id": cycle_id, "number": cycle_num} if cycle_id else None,
        "parent": {"identifier": parent} if parent else None,
        "children": {"nodes": [{"identifier": c} for c in children]},
        "labels": {"nodes": [{"name": lbl} for lbl in labels]},
        "relations": {"nodes": [{"type": "blocks", "relatedIssue": {"identifier": b}} for b in blocks]},
        "inverseRelations": {"nodes": [{"type": "blocks", "issue": {"identifier": b}} for b in blocked_by]},
        "attachments": {"nodes": list(attachments)},
    }


class BridgeTests(BridgeTestBase):
    def test_v6_migration_from_v4_and_idempotency(self):
        with closing(sqlite3.connect(paths.database())) as con, con:
            for migration in state._MIGRATIONS[:4]:
                for stmt in migration:
                    con.execute(stmt)
            con.execute("PRAGMA user_version = 4")
        state.init()
        with state.transaction() as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], len(state._MIGRATIONS))
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"tickets", "ticket_dependencies", "decision_records",
                             "ticket_questions", "bridge_digest_runs"} <= tables)
            # Re-running every statement of v6 migration is idempotent.
            for stmt in state._MIGRATIONS[5]:
                con.execute(stmt)

    def test_linear_api_fails_when_exit_zero_with_graphql_errors(self):
        self.set_linear_data({
            "api_rc": 0,
            "api_response": {"data": None, "errors": [{"message": "Entity not found: LIN-999"}]},
        })
        with self.assertRaisesRegex(linear_bridge.BridgeError, "Entity not found"):
            linear_bridge.linear_api("query { issue(id: \"LIN-999\") { id } }")

    def test_linear_comment_reply_uses_reply_to_flag(self):
        top = linear_bridge.linear_comment_add("LIN-42", "Top level comment")
        self.assertIsNone(top["reply_to"])
        self.assertTrue(top["comment_id"])
        reply = linear_bridge.linear_comment_add("LIN-42", "Reply text", reply_to="cmt-123")
        self.assertEqual(reply["reply_to"], "cmt-123")
        calls = self.linear_calls()
        self.assertNotIn("--reply-to", calls[0])
        self.assertIn("--reply-to", calls[1])
        self.assertEqual(calls[1][calls[1].index("--reply-to") + 1], "cmt-123")

    # --- helpers -------------------------------------------------------------------------

    def set_issues(self, nodes, cycle="cyc-2"):
        self.set_linear_data({"api_response": {"data": {
            "teams": {"nodes": [{"id": "t1", "key": "LIN", "activeCycle": {"id": cycle, "number": 2}}]},
            "issues": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": list(nodes)},
        }}})

    def gh_issue(self, num, body="Old body", title="Old title", state="OPEN", slug="mjozefiak/lintel"):
        return {"number": num, "title": title, "body": body, "state": state, "labels": [],
                "url": f"https://github.com/{slug}/issues/{num}"}

    def external_writes(self):
        """Every call that could change GitHub or Linear (anything but reads)."""
        gh = [c["args"] for c in self.gh_data().get("calls", [])
              if c["args"][:2] not in (["auth", "token"], ["issue", "list"])]
        linear = [c for c in self.linear_calls() if c[0] != "api" or "mutation" in c[-1].lower()]
        return gh, linear

    def db_files(self):
        return sorted(p.name for p in self.root.iterdir() if p.name.startswith("state.db"))

    # --- sync is local-only --------------------------------------------------------------

    def test_sync_dry_run_then_apply_is_local_only_and_never_writes_externally(self):
        self.set_gh_data({"issues": {
            "mjozefiak/lintel": {"50": self.gh_issue(50)}, "mjozefiak/lintel-web": {}}})
        self.set_issues([
            _issue_node("LIN-101", "Core sync", blocks=("LIN-102",), attachments=[
                {"url": "https://github.com/mjozefiak/lintel/issues/50", "sourceType": "github"}]),
            _issue_node("LIN-102", "Follow-up task", blocked_by=("LIN-101",)),
            _issue_node("LIN-103", "Landing page", labels=("area:web",)),
        ])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(["bridge", "sync", "--json"]), 0)
        plan = json.loads(buf.getvalue())
        self.assertEqual(plan["mode"], "dry-run")
        kinds = {(a["linear_id"], a["action"]) for a in plan["actions"]}
        self.assertIn(("LIN-101", "link_existing"), kinds)
        self.assertEqual({a["action"] for a in plan["actions"]} - {"link_existing", "update_state"}, set())
        self.assertEqual(plan["unlinked"], ["LIN-102", "LIN-103"])
        self.assertEqual(plan["dependencies"]["added"], [["LIN-101", "LIN-102"]])
        self.assertEqual(self.db_files(), [])  # the dry-run created no database

        applied = linear_bridge.sync(apply=True)
        self.assertEqual(applied["mode"], "apply")
        t101, t102 = linear_bridge.get_ticket("LIN-101"), linear_bridge.get_ticket("LIN-102")
        self.assertEqual((t101["repo"], t101["gh_issue"]), ("lintel", 50))
        self.assertIsNone(t102["gh_issue"])  # no GitHub issue is created by sync
        self.assertEqual((t101["blocks"], t102["blocked_by"]), (["LIN-102"], ["LIN-101"]))
        self.assertEqual(self.external_writes(), ([], []))
        self.assertEqual(set(self.gh_data()["issues"]["mjozefiak/lintel"]), {"50"})
        self.assertEqual(self.gh_data()["issues"]["mjozefiak/lintel"]["50"]["body"], "Old body")

        noop = linear_bridge.sync()
        self.assertEqual(noop["actions"], [])
        self.assertEqual(noop["dependencies"], {"added": [], "removed": []})

    def test_first_sync_of_132_tickets_on_a_new_database_makes_zero_external_writes(self):
        issues = {str(n): self.gh_issue(n, body=f"gh note {n}", title=f"GH title {n}")
                  for n in range(1, 133)}
        self.set_gh_data({"issues": {"mjozefiak/lintel": issues, "mjozefiak/lintel-web": {}}})
        self.set_issues([
            _issue_node(f"LIN-{n}", f"Linear title {n}", description=f"linear text {n}",
                        state_name="Done" if n % 7 == 0 else "In Progress",
                        state_type="completed" if n % 7 == 0 else "started",
                        cycle_id="cyc-2" if n > 2 else "cyc-1",
                        attachments=[{"url": f"https://github.com/mjozefiak/lintel/issues/{n}",
                                      "sourceType": "github"}])
            for n in range(1, 133)])
        applied = linear_bridge.sync(apply=True)
        self.assertEqual(len(linear_bridge.list_tickets()), 132)
        self.assertEqual({a["action"] for a in applied["actions"]}, {"link_existing"})
        self.assertEqual(len(applied["actions"]), 132)
        self.assertEqual(self.external_writes(), ([], []))
        self.assertTrue(all(i["body"] == f"gh note {n}"
                            for n, i in ((int(k), v) for k, v in
                                         self.gh_data()["issues"]["mjozefiak/lintel"].items())))

        # The same 132 tickets with no links at all: still nothing is created, all reported.
        self.set_gh_data({"issues": {"mjozefiak/lintel": {}, "mjozefiak/lintel-web": {}}})
        self.set_issues([_issue_node(f"LIN-{n}", f"T{n}") for n in range(200, 332)])
        fresh = linear_bridge.sync(apply=True)
        self.assertEqual(len(fresh["unlinked"]), 132)
        self.assertEqual(self.external_writes(), ([], []))

    def test_dry_run_creates_no_file_and_leaves_an_old_database_byte_identical(self):
        import hashlib
        self.set_issues([_issue_node("LIN-1", "One"), _issue_node("LIN-2", "Two")])
        linear_bridge.sync()
        self.assertEqual(self.db_files(), [])  # no database yet -> an empty state, no file

        with closing(sqlite3.connect(paths.database())) as con, con:
            for migration in state._MIGRATIONS[:4]:
                for stmt in migration:
                    con.execute(stmt)
            con.execute("PRAGMA user_version = 4")
        def fingerprint():
            return (paths.database().read_bytes(), self.db_files())
        before = fingerprint()
        result = linear_bridge.sync()
        self.assertEqual(result["tickets_seen"], 2)
        self.assertEqual(fingerprint(), before)
        with closing(sqlite3.connect(paths.database())) as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 4)  # not migrated

        # A current database (WAL) is read without a write, a migration or a side file.
        paths.database().unlink()
        state.init()
        before = fingerprint()
        linear_bridge.sync()
        self.assertEqual(fingerprint(), before)
        self.assertEqual(hashlib.sha256(before[0]).hexdigest(),
                         hashlib.sha256(paths.database().read_bytes()).hexdigest())

    def test_dry_run_on_a_copy_of_an_active_database_creates_no_shm_file(self):
        import hashlib
        import shutil
        state.init()
        live = sqlite3.connect(paths.database())  # keeps the WAL un-checkpointed, as a writer would
        self.addCleanup(live.close)
        live.execute("PRAGMA wal_autocheckpoint = 0")
        live.execute("INSERT INTO tickets (linear_id, repo, state, updated_at) "
                     "VALUES ('LIN-77', 'lintel', 'idea', 'now')")
        live.commit()
        wal = Path(str(paths.database()) + "-wal")
        self.assertGreater(wal.stat().st_size, 0)

        copy_dir = self.root / "copied-state"
        copy_dir.mkdir()
        shutil.copyfile(paths.database(), copy_dir / "state.db")
        shutil.copyfile(wal, copy_dir / "state.db-wal")  # the -shm is not copied
        os.environ["AH_STATE_DIR"] = str(copy_dir)
        self.assertEqual(paths.database(), copy_dir / "state.db")

        def fingerprint():
            return sorted((p.name, hashlib.sha256(p.read_bytes()).hexdigest()) for p in copy_dir.iterdir())
        before = fingerprint()
        self.assertEqual([n for n, _ in before], ["state.db", "state.db-wal"])
        self.set_issues([_issue_node("LIN-77", "Seventy-seven"), _issue_node("LIN-78", "Other")])
        plan = linear_bridge.sync()
        self.assertEqual(plan["tickets_seen"], 2)
        with state.readonly() as db:  # the row that only exists in the copied WAL is read
            self.assertEqual([r[0] for r in db.execute("SELECT linear_id FROM tickets")], ["LIN-77"])
        self.assertEqual(fingerprint(), before)  # no -shm, no change to the copied files
        self.assertEqual(sorted(p.name for p in Path(tempfile.gettempdir()).glob("ah-readonly-*")),
                         [])  # and the temporary copy is gone

    # --- repo always comes from the link --------------------------------------------------

    def test_attachment_repo_wins_over_the_default_repo_of_a_local_row(self):
        from ah import decisions
        # `spec-update` made a local row with no GitHub link, in the default repo.
        decisions.update_spec("LIN-1", "v1")
        self.assertEqual(linear_bridge.get_ticket("LIN-1")["repo"], "lintel")
        self.set_gh_data({"issues": {
            "mjozefiak/lintel": {"7": self.gh_issue(7, body="a different, unrelated issue")},
            "mjozefiak/lintel-web": {"7": self.gh_issue(7, slug="mjozefiak/lintel-web")}}})
        self.set_issues([_issue_node("LIN-1", "Web thing", attachments=[
            {"url": "https://github.com/mjozefiak/lintel-web/issues/7", "sourceType": "github"}])])
        linear_bridge.sync(apply=True)
        ticket = linear_bridge.get_ticket("LIN-1")
        self.assertEqual((ticket["repo"], ticket["gh_issue"]), ("lintel-web", 7))
        self.assertEqual(self.external_writes(), ([], []))  # the unrelated lintel#7 is untouched

    def test_conflicting_links_skip_the_ticket_with_a_reason(self):
        linear_bridge.link_ticket("LIN-1", "lintel", 3, title="kept")
        self.set_gh_data({"issues": {
            "mjozefiak/lintel": {"3": self.gh_issue(3)},
            "mjozefiak/lintel-web": {"7": self.gh_issue(7, slug="mjozefiak/lintel-web")}}})
        self.set_issues([
            _issue_node("LIN-1", "Conflicted", attachments=[
                {"url": "https://github.com/mjozefiak/lintel-web/issues/7", "sourceType": "github"}]),
            _issue_node("LIN-2", "Steals #3", attachments=[
                {"url": "https://github.com/mjozefiak/lintel/issues/3", "sourceType": "github"}]),
        ])
        plan = linear_bridge.sync()
        reasons = {i["linear_id"]: i["reason"] for i in plan["skipped"]}
        self.assertIn("link_conflict", reasons["LIN-1"])
        self.assertIn("gh_issue_taken", reasons["LIN-2"])
        applied = linear_bridge.sync(apply=True)
        self.assertEqual(applied["tickets_seen"], 0)
        one = linear_bridge.get_ticket("LIN-1")
        self.assertEqual((one["repo"], one["gh_issue"], one["title"]), ("lintel", 3, "kept"))
        self.assertIsNone(linear_bridge.get_ticket("LIN-2"))
        self.assertEqual(self.external_writes(), ([], []))

    # --- the bridge never writes to GitHub or Linear (except decision comments) -----------------

    def test_there_is_no_push_command_and_no_github_write_anywhere_in_the_code(self):
        import re
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            cli.main(["bridge", "push", "LIN-1"])
        self.assertEqual(ctx.exception.code, 2)
        for name in ("push", "gh_run", "gh_token", "fetch_gh_issues"):
            self.assertFalse(hasattr(linear_bridge, name), name)
        pattern = re.compile(r"issue\W+(create|edit|close|reopen|delete|transfer)\b|ah:linear|mutation\b",
                             re.I)
        offenders = [f"{path.name}:{n}: {line.strip()}"
                     for path in sorted((Path(linear_bridge.__file__).parent).glob("*.py"))
                     for n, line in enumerate(path.read_text().splitlines(), 1)
                     if pattern.search(line) and "issue comment add" not in line]
        self.assertEqual(offenders, [])
        # The only Linear write is the decision comment, and sync makes no external write at all.
        self.set_issues([_issue_node("LIN-1", "One", attachments=[
            {"url": "https://github.com/mjozefiak/lintel/issues/5", "sourceType": "github"}])])
        linear_bridge.sync()
        linear_bridge.sync(apply=True)
        self.assertEqual(self.gh_data().get("calls", []), [])
        self.assertEqual(self.external_writes(), ([], []))

    def test_a_marker_in_a_github_body_is_not_a_link(self):
        self.set_gh_data({"issues": {"mjozefiak/lintel": {
            "60": self.gh_issue(60, body="text\n<!-- ah:linear:LIN-9 -->\n")}}})
        self.set_issues([_issue_node("LIN-9", "Nine")])
        linear_bridge.sync(apply=True)
        self.assertIsNone(linear_bridge.get_ticket("LIN-9")["gh_issue"])
        self.assertEqual(self.gh_data().get("calls", []), [])

    def test_changing_the_repo_never_carries_a_stored_pr_number_to_it(self):
        self.set_issues([_issue_node("LIN-1", "Web", attachments=[
            {"url": "https://github.com/mjozefiak/lintel-web/pull/7", "sourceType": "github"}])])
        linear_bridge.sync(apply=True)
        ticket = linear_bridge.get_ticket("LIN-1")
        self.assertEqual((ticket["repo"], ticket["gh_pr"], ticket["gh_issue"]), ("lintel-web", 7, None))

        # Later Linear only shows an issue in the other repo: the stored (lintel-web, 7) pair conflicts.
        self.set_issues([_issue_node("LIN-1", "Web", attachments=[
            {"url": "https://github.com/mjozefiak/lintel/issues/9", "sourceType": "github"}])])
        for apply in (False, True):
            plan = linear_bridge.sync(apply=apply)
            self.assertEqual([(i["linear_id"], i["reason"].split(":")[0]) for i in plan["skipped"]],
                             [("LIN-1", "link_conflict")])
            self.assertEqual(plan["actions"], [])
        ticket = linear_bridge.get_ticket("LIN-1")
        self.assertEqual((ticket["repo"], ticket["gh_pr"], ticket["gh_issue"]), ("lintel-web", 7, None))

        # A PR in the same repo as the stored one is fine, and a fresh attachment replaces the number.
        self.set_issues([_issue_node("LIN-1", "Web", attachments=[
            {"url": "https://github.com/mjozefiak/lintel-web/pull/8", "sourceType": "github"}])])
        linear_bridge.sync(apply=True)
        self.assertEqual(linear_bridge.get_ticket("LIN-1")["gh_pr"], 8)

    # --- waiting follows current facts -----------------------------------------------------

    def test_needs_decision_cleared_in_linear_releases_the_ticket_to_the_queue(self):
        from ah import queue
        self.set_gh_data({"issues": {"mjozefiak/lintel": {}, "mjozefiak/lintel-web": {}}})
        self.set_issues([_issue_node("LIN-5", "Five", state_name="Needs decision", state_type="unstarted")])
        linear_bridge.sync(apply=True)
        self.assertEqual(linear_bridge.get_ticket("LIN-5")["state"], "spec_waiting")
        self.assertIsNone(queue.next_ticket())

        self.set_issues([_issue_node("LIN-5", "Five", state_name="Todo", state_type="unstarted",
                                     labels=["state:agent-ready"])])
        linear_bridge.sync(apply=True)
        ticket = linear_bridge.get_ticket("LIN-5")
        self.assertEqual((ticket["state"], ticket["waiting_decision"]), ("idea", False))
        self.assertEqual(queue.next_ticket()["linear_id"], "LIN-5")

    def test_sync_keeps_a_ticket_waiting_for_reapproval_after_a_spec_change(self):
        from ah import decisions, queue
        wt = self.root / "wt-sync"
        wt.mkdir()
        self.set_gh_data({"issues": {"mjozefiak/lintel": {}, "mjozefiak/lintel-web": {}}})
        self.set_issues([_issue_node("LIN-6", "Six", state_name="Todo", state_type="unstarted")])
        decisions.record("LIN-6", "ok", "v1", worktree=wt, post_linear=False)
        linear_bridge.sync(apply=True)
        self.assertEqual(linear_bridge.get_ticket("LIN-6")["state"], "spec_approved")
        decisions.update_spec("LIN-6", "v2")
        linear_bridge.sync(apply=True)
        ticket = linear_bridge.get_ticket("LIN-6")
        self.assertEqual((ticket["state"], ticket["waiting_decision"]), ("spec_waiting", True))
        self.assertIsNone(queue.next_ticket())

    def test_om_labels_survive_reconciliation_and_label_only_changes(self):
        from ah import decisions, queue
        def sync(labels):
            self.set_issues([_issue_node("LIN-1", "Story", state_type="unstarted", labels=labels)])
            return linear_bridge.sync(apply=True)
        sync(["state:needs-decision", "state:agent-ready"])
        self.assertEqual(linear_bridge.get_ticket("LIN-1")["state"], "spec_waiting")
        decisions.record("LIN-1", "OK", "v1", worktree=self.root, post_linear=False)
        self.assertTrue(linear_bridge.get_ticket("LIN-1")["waiting_decision"])
        self.assertIsNone(queue.next_ticket())
        sync(["state:agent-ready"])
        self.assertEqual(queue.next_ticket()["linear_id"], "LIN-1")
        self.assertTrue(sync([])["actions"])
        self.assertEqual(queue.rank()["skipped"][0]["skip_reasons"], ["not_agent_ready"])
        self.assertEqual(sync([])["actions"], [])

    def test_manual_repo_change_requires_explicit_pr_resolution(self):
        self.set_issues([_issue_node("LIN-1", "Web", attachments=[
            {"url": "https://github.com/mjozefiak/lintel-web/pull/7"}])])
        linear_bridge.sync(apply=True)
        link = linear_bridge.link_ticket
        with self.assertRaisesRegex(linear_bridge.BridgeError, "--pr"):
            link("LIN-1", "lintel", 9)
        self.assertEqual(linear_bridge.get_ticket("LIN-1")["repo"], "lintel-web")
        self.assertEqual(link("LIN-1", "lintel-web", 9)["gh_pr"], 7)
        with self.assertRaises(ValueError):
            link("LIN-1", "lintel", 9, gh_pr=0)
        self.assertEqual(link("LIN-1", "lintel", 9, gh_pr=12)["gh_pr"], 12)
        self.assertIsNone(link("LIN-1", "lintel-web", 9, clear_pr=True)["gh_pr"])

    def test_bridge_config_validation(self):
        cfg = config.load()
        self.assertEqual(cfg["bridge"]["linear_team"], "LIN")
        self.assertNotIn("gh_cli", linear_bridge.bridge_config(cfg))
        self.local_toml.write_text('[bridge]\ngh_cli = "/bin/gh"\n')
        with self.assertRaises(config.ConfigError):
            config.load()
        self.local_toml.write_text('[bridge]\ndefault_repo = "nonexistent"\n')
        with self.assertRaises(config.ConfigError):
            config.load()
        self.local_toml.write_text('[bridge]\ndigest_hours = [25]\n')
        with self.assertRaises(config.ConfigError):
            config.load()
