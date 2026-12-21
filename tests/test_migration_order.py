import sqlite3
from contextlib import closing

from ah import paths, state
from tests.support import IsolatedTest


class MigrationOrderTests(IsolatedTest):
    """Released schema versions must never be renumbered (real state.db is already at v5)."""

    def _tables_at(self, version):
        state.init()
        with closing(sqlite3.connect(paths.database())) as db:
            return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def test_v5_is_supervisor_and_v6_is_bridge(self):
        self.assertIn("retry_events", {s.split("(")[0].split()[-1] for s in state._MIGRATIONS[4] if "CREATE TABLE" in s})
        self.assertTrue(any("tickets" in s for s in state._MIGRATIONS[5]))
        tables = self._tables_at(len(state._MIGRATIONS))
        self.assertTrue({"retry_events", "deferred", "tickets", "decision_records"} <= tables)

    def test_v7_is_packages_and_follows_bridge(self):
        self.assertEqual(len(state._MIGRATIONS), 7)
        self.assertTrue(any("packages" in s for s in state._MIGRATIONS[6]))
        self.assertFalse(any(m == () for m in state._MIGRATIONS), "no empty reserved migration")
        self.assertIn("packages", self._tables_at(7))
