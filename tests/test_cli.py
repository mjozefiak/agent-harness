import json
import subprocess

from ah import paths
from tests.support import IsolatedTest


class CliTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        link = self.root / "second link"
        link.symlink_to(paths.ROOT / "bin" / "ah")
        self.bin = self.root / "ah"
        self.bin.symlink_to(link.name)

    def cli(self, *args, code=0):
        proc = subprocess.run([self.bin, *args], cwd=self.root, text=True, capture_output=True)
        self.assertEqual(proc.returncode, code, proc.stderr)
        return proc.stdout if not code else proc.stderr

    def test_config(self):
        self.assertEqual(self.cli("config", "validate"), "OK\n")
        self.assertIn("profiles", json.loads(self.cli("config", "show", "--json")))
        (self.root / "ah-local.toml").write_text('[roles]\nimpl="typo"\n')
        self.assertIn("roles.impl", self.cli("config", "validate", code=1))

    def test_state(self):
        self.assertIn(str(paths.database()), self.cli("state", "init"))
        self.assertTrue(paths.database().is_file())
        self.assertIn("ATTEMPT", self.cli("state", "ls", "--active"))
        self.assertIn("unknown attempt", self.cli("state", "show", "x", code=1))

    def test_ledger(self):
        paths.ledger().write_text('{"model":"opus","t":"2026-03-02"}\n{"model":"sonnet"}\n')
        self.assertEqual(json.loads(self.cli("ledger", "tail", "-n", "1")), {"model": "sonnet"})
        stats = self.cli("ledger", "stats", "--since", "2026-03-02")
        self.assertIn("claude-opus-5-5", stats)
        self.assertNotIn("sonnet", stats)

    def test_argument_errors(self):
        self.assertIn("unrecognized arguments", self.cli("state", "ls", "--oops", code=2))
