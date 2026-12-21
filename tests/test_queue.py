import contextlib
import io
import json

from ah import cli, queue, state
from tests.support import IsolatedTest


def _insert_ticket(linear_id, *, repo="lintel", ticket_state="in_progress",
                   in_active_cycle=0, priority=3, waiting=0, deferred_until=None,
                   is_block=0, parent_id=None, gh_issue=None, title="", labels=("state:agent-ready",)):
    with state.transaction() as db:
        db.execute("""INSERT INTO tickets (
            linear_id, repo, gh_issue, title, state, in_active_cycle,
            priority, waiting_decision, deferred_until, is_block, parent_id, labels_json, updated_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            linear_id, repo, gh_issue, title or linear_id, ticket_state,
            1 if in_active_cycle else 0, priority, 1 if waiting else 0,
            deferred_until, 1 if is_block else 0, parent_id, json.dumps(labels), state.now(),
        ))


def _insert_dep(blocker, blocked):
    with state.transaction() as db:
        db.execute("INSERT INTO ticket_dependencies VALUES (?, ?, 'linear', ?)",
                   (blocker, blocked, state.now()))


class QueueTests(IsolatedTest):
    def test_active_cycle_then_critical_path_order(self):
        # Backlog ticket with long critical path: LIN-1 -> LIN-2 -> LIN-3
        _insert_ticket("LIN-1", in_active_cycle=0, priority=1)
        _insert_ticket("LIN-2", in_active_cycle=0, priority=1)
        _insert_ticket("LIN-3", in_active_cycle=0, priority=1)
        _insert_dep("LIN-1", "LIN-2")
        _insert_dep("LIN-2", "LIN-3")

        # Active cycle tickets: standalone LIN-10 (P1) vs critical-path root LIN-20 -> LIN-21 -> LIN-22 (P3)
        _insert_ticket("LIN-10", in_active_cycle=1, priority=1)
        _insert_ticket("LIN-20", in_active_cycle=1, priority=3)
        _insert_ticket("LIN-21", in_active_cycle=1, priority=3)
        _insert_ticket("LIN-22", in_active_cycle=1, priority=3)
        _insert_dep("LIN-20", "LIN-21")
        _insert_dep("LIN-21", "LIN-22")

        nxt = queue.next_ticket(now="2026-12-21T10:00:00Z")
        self.assertEqual(nxt["linear_id"], "LIN-20")
        self.assertTrue(nxt["in_active_cycle"])
        self.assertEqual(nxt["critical_path_depth"], 2)
        self.assertEqual(nxt["downstream_count"], 2)

        ranked = queue.rank(now="2026-12-21T10:00:00Z")
        self.assertEqual([t["linear_id"] for t in ranked["eligible"]], ["LIN-20", "LIN-10", "LIN-1"])

        # Complete LIN-20 -> LIN-21 unblocks and becomes next (active cycle, cp=1).
        with state.transaction() as db:
            db.execute("UPDATE tickets SET state='accepted' WHERE linear_id='LIN-20'")
        nxt2 = queue.next_ticket(now="2026-12-21T10:05:00Z")
        self.assertEqual(nxt2["linear_id"], "LIN-21")
        self.assertEqual(nxt2["critical_path_depth"], 1)

    def test_skips_blocked_waiting_deferred_blocks_and_terminal(self):
        _insert_ticket("LIN-100", in_active_cycle=1, is_block=1, title="Blok 1")
        _insert_ticket("LIN-101", in_active_cycle=1, waiting=1, parent_id="LIN-100")
        _insert_ticket("LIN-102", in_active_cycle=1, deferred_until="2026-12-21T18:00:00Z")
        _insert_ticket("LIN-103", in_active_cycle=1, ticket_state="accepted")
        _insert_ticket("LIN-104", in_active_cycle=1, ticket_state="build_ready")
        _insert_ticket("LIN-105", in_active_cycle=1, ticket_state="in_progress")
        _insert_dep("LIN-101", "LIN-105")  # blocked by waiting ticket LIN-101
        _insert_ticket("LIN-106", in_active_cycle=0, ticket_state="spec_approved")

        ranked = queue.rank(now="2026-12-21T12:00:00Z")
        self.assertEqual([t["linear_id"] for t in ranked["eligible"]], ["LIN-106"])
        reasons = {t["linear_id"]: set(t["skip_reasons"]) for t in ranked["skipped"]}
        self.assertIn("block_parent", reasons["LIN-100"])
        self.assertIn("waiting_decision", reasons["LIN-101"])
        self.assertIn("deferred", reasons["LIN-102"])
        self.assertIn("terminal", reasons["LIN-103"])
        self.assertIn("build_ready", reasons["LIN-104"])
        self.assertIn("blocked", reasons["LIN-105"])

        # Once deferral expires, LIN-102 becomes eligible and beats backlog LIN-106.
        nxt = queue.next_ticket(now="2026-12-21T19:00:00Z")
        self.assertEqual(nxt["linear_id"], "LIN-102")

    def test_only_agent_ready_stories_enter_the_queue(self):
        _insert_ticket("LIN-1", labels=[])
        _insert_ticket("LIN-2", labels=["state:agent-ready-later"])
        _insert_ticket("LIN-3", is_block=1, labels=[])
        _insert_ticket("LIN-4", parent_id="LIN-3")
        ranked = queue.rank()
        self.assertEqual([t["linear_id"] for t in ranked["eligible"]], ["LIN-4"])
        self.assertEqual([t["skip_reasons"] for t in ranked["skipped"]],
                         [["not_agent_ready"], ["not_agent_ready"], ["block_parent"]])
        self.assertEqual(queue.next_ticket(include_blocks=True)["linear_id"], "LIN-3")

    def test_dependency_cycle_does_not_hang(self):
        _insert_ticket("LIN-301", in_active_cycle=1)
        _insert_ticket("LIN-302", in_active_cycle=1)
        _insert_dep("LIN-301", "LIN-302")
        _insert_dep("LIN-302", "LIN-301")
        ranked = queue.rank(now="2026-12-21T12:00:00Z")
        self.assertEqual(ranked["eligible"], [])
        self.assertEqual(len(ranked["skipped"]), 2)

    def test_cli_queue_next_and_ls(self):
        _insert_ticket("LIN-50", in_active_cycle=1, gh_issue=420, title="Top ticket")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["queue", "next", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["linear_id"], "LIN-50")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["queue", "ls", "--all", "--json"]), 0)
        data = json.loads(out.getvalue())
        self.assertEqual(len(data["eligible"]), 1)
