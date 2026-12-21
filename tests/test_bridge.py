import contextlib
import io
import json
import os
import sqlite3
import stat
import sys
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
            f'[bridge]\nlinear_cli = "{self.linear_bin}"\ngh_cli = "{self.gh_bin}"\n'
        )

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
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 6)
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

    def test_gh_uses_repo_gh_config_dir_and_sanitizes_token_on_error(self):
        os.environ["GH_TOKEN"] = "ambient_wrong_token"
        self.set_gh_data({"token": "repo_only_secret_999", "fail_with_secret": True})
        with self.assertRaises(linear_bridge.BridgeError) as ctx:
            linear_bridge.gh_run("lintel", ["issue", "list", "-R", "mjozefiak/lintel"])
        self.assertNotIn("repo_only_secret_999", str(ctx.exception))
        self.assertIn("[redacted]", str(ctx.exception))
        calls = self.gh_data()["calls"]
        self.assertEqual(calls[0]["args"], ["auth", "token"])
        self.assertTrue(calls[0]["gh_config_dir"].endswith("/.config/gh-lintel"))
        self.assertFalse(calls[0]["has_token"])  # ambient GH_TOKEN stripped for auth token lookup
        self.assertEqual(calls[1]["token"], "repo_only_secret_999")

    def test_sync_default_dry_run_then_apply_create_link_edit_cancel_reopen_deps(self):
        # Initial Linear state:
        # - LIN-101 already attached to GH #50 in mjozefiak/lintel
        # - LIN-102 new issue in mjozefiak/lintel, blocked by LIN-101
        # - LIN-103 web issue (area:web -> lintel-web)
        self.set_gh_data({
            "issues": {
                "mjozefiak/lintel": {
                    "50": {"number": 50, "title": "Old title", "body": "Old body",
                           "state": "OPEN", "labels": [],
                           "url": "https://github.com/mjozefiak/lintel/issues/50"},
                },
                "mjozefiak/lintel-web": {},
            },
        })
        self.set_linear_data({
            "api_response": {
                "data": {
                    "teams": {"nodes": [{"id": "t1", "key": "LIN", "activeCycle": {"id": "cyc-2", "number": 2}}]},
                    "issues": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            _issue_node(
                                "LIN-101", "Core sync",
                                attachments=[{"url": "https://github.com/mjozefiak/lintel/issues/50", "sourceType": "github"}],
                                blocks=("LIN-102",),
                            ),
                            _issue_node("LIN-102", "Follow-up task", blocked_by=("LIN-101",)),
                            _issue_node("LIN-103", "Landing page", labels=("area:web",)),
                        ],
                    },
                }
            }
        })

        # 1. Default CLI `ah bridge sync` is dry-run: plans changes, touches nothing.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(["bridge", "sync", "--json"]), 0)
        plan = json.loads(buf.getvalue())
        self.assertEqual(plan["mode"], "dry-run")
        action_kinds = {(a["linear_id"], a["action"]) for a in plan["actions"]}
        self.assertIn(("LIN-101", "link_existing"), action_kinds)
        self.assertIn(("LIN-101", "update_gh_issue"), action_kinds)
        self.assertIn(("LIN-102", "create_gh_issue"), action_kinds)
        self.assertIn(("LIN-103", "create_gh_issue"), action_kinds)
        self.assertEqual(plan["dependencies"]["added"], [["LIN-101", "LIN-102"]])
        # Verify nothing written to state.db or GH.
        self.assertEqual(linear_bridge.list_tickets(), [])
        self.assertEqual(set(self.gh_data()["issues"]["mjozefiak/lintel"]), {"50"})
        self.assertEqual(self.gh_data()["issues"]["mjozefiak/lintel-web"], {})

        # 2. Apply sync: persists durable LIN<->GH links, creates issues, updates deps.
        applied = linear_bridge.sync(apply=True)
        self.assertEqual(applied["mode"], "apply")
        t101 = linear_bridge.get_ticket("LIN-101")
        t102 = linear_bridge.get_ticket("LIN-102")
        t103 = linear_bridge.get_ticket("LIN-103")
        self.assertEqual((t101["repo"], t101["gh_issue"]), ("lintel", 50))
        self.assertEqual((t102["repo"], t102["gh_issue"]), ("lintel", 51))
        self.assertEqual((t103["repo"], t103["gh_issue"]), ("lintel-web", 101))
        self.assertEqual(t101["blocks"], ["LIN-102"])
        self.assertEqual(t102["blocked_by"], ["LIN-101"])
        gh102_body = self.gh_data()["issues"]["mjozefiak/lintel"]["51"]["body"]
        self.assertIn("Blocked by: LIN-101 (#50)", gh102_body)
        gh101_body = self.gh_data()["issues"]["mjozefiak/lintel"]["50"]["body"]
        self.assertIn("Blocks: LIN-102 (#51)", gh101_body)

        # Idempotent: immediate dry-run sync plans zero actions.
        noop = linear_bridge.sync(apply=False)
        self.assertEqual(noop["actions"], [])
        self.assertEqual(noop["dependencies"], {"added": [], "removed": []})

        # 3. Cancel LIN-102 and edit LIN-101 title -> apply closes GH#101 and updates GH#50.
        self.set_linear_data({
            "api_response": {
                "data": {
                    "teams": {"nodes": [{"id": "t1", "key": "LIN", "activeCycle": {"id": "cyc-2", "number": 2}}]},
                    "issues": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            _issue_node("LIN-101", "Core sync v2", blocks=("LIN-102",)),
                            _issue_node("LIN-102", "Follow-up task", state_name="Canceled",
                                        state_type="canceled", blocked_by=("LIN-101",)),
                            _issue_node("LIN-103", "Landing page", labels=("area:web",)),
                        ],
                    },
                }
            }
        })
        res_cancel = linear_bridge.sync(apply=True)
        kinds = {(a["linear_id"], a["action"]) for a in res_cancel["actions"]}
        self.assertIn(("LIN-101", "update_gh_issue"), kinds)
        self.assertIn(("LIN-102", "close_gh_issue"), kinds)
        self.assertEqual(self.gh_data()["issues"]["mjozefiak/lintel"]["51"]["state"], "CLOSED")
        self.assertEqual(linear_bridge.get_ticket("LIN-102")["state"], "canceled")
        self.assertEqual(self.gh_data()["issues"]["mjozefiak/lintel"]["50"]["title"], "Core sync v2")

        # 4. Reopen LIN-102 (and remove blocks edge) -> reopens GH#101 and updates deps.
        self.set_linear_data({
            "api_response": {
                "data": {
                    "teams": {"nodes": [{"id": "t1", "key": "LIN", "activeCycle": {"id": "cyc-2", "number": 2}}]},
                    "issues": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            _issue_node("LIN-101", "Core sync v2"),
                            _issue_node("LIN-102", "Follow-up task", state_name="Todo", state_type="unstarted"),
                            _issue_node("LIN-103", "Landing page", labels=("area:web",)),
                        ],
                    },
                }
            }
        })
        res_reopen = linear_bridge.sync(apply=True)
        kinds = {(a["linear_id"], a["action"]) for a in res_reopen["actions"]}
        self.assertIn(("LIN-102", "reopen_gh_issue"), kinds)
        self.assertEqual(res_reopen["dependencies"]["removed"], [["LIN-101", "LIN-102"]])
        self.assertEqual(self.gh_data()["issues"]["mjozefiak/lintel"]["51"]["state"], "OPEN")
        self.assertEqual(linear_bridge.get_ticket("LIN-102")["blocked_by"], [])

        # 5. Complete LIN-103 -> accepted (GH closed), then reopen -> fixes (GH reopened).
        self.set_linear_data({
            "api_response": {
                "data": {
                    "teams": {"nodes": [{"id": "t1", "key": "LIN", "activeCycle": {"id": "cyc-2", "number": 2}}]},
                    "issues": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            _issue_node("LIN-103", "Landing page", state_name="Done",
                                        state_type="completed", labels=("area:web",)),
                        ],
                    },
                }
            }
        })
        linear_bridge.sync(apply=True, repo="lintel-web")
        self.assertEqual(linear_bridge.get_ticket("LIN-103")["state"], "accepted")
        self.assertEqual(self.gh_data()["issues"]["mjozefiak/lintel-web"]["101"]["state"], "CLOSED")

        self.set_linear_data({
            "api_response": {
                "data": {
                    "teams": {"nodes": [{"id": "t1", "key": "LIN", "activeCycle": {"id": "cyc-2", "number": 2}}]},
                    "issues": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            _issue_node("LIN-103", "Landing page", state_name="In Progress",
                                        state_type="started", labels=("area:web",)),
                        ],
                    },
                }
            }
        })
        linear_bridge.sync(apply=True, repo="lintel-web")
        self.assertEqual(linear_bridge.get_ticket("LIN-103")["state"], "fixes")
        self.assertEqual(self.gh_data()["issues"]["mjozefiak/lintel-web"]["101"]["state"], "OPEN")

    def test_bridge_config_validation(self):
        cfg = config.load()
        self.assertEqual(cfg["bridge"]["linear_team"], "LIN")
        self.local_toml.write_text('[bridge]\ndefault_repo = "nonexistent"\n')
        with self.assertRaises(config.ConfigError):
            config.load()
        self.local_toml.write_text('[bridge]\ndigest_hours = [25]\n')
        with self.assertRaises(config.ConfigError):
            config.load()
