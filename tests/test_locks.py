import fcntl
import subprocess
from unittest.mock import patch

from ah import locks
from support import IsolatedTest


class LockTests(IsolatedTest):
    @patch("ah.locks.subprocess.run", return_value=subprocess.CompletedProcess([], 7))
    def test_repo_build_slots_and_child_return_code(self, run):
        (self.root / "ah-local.toml").write_text("[repos.lintel]\nbuild_slots=2\n")
        with locks.state_lock("build-1"):
            self.assertEqual(locks.run("build", "lintel", ["build-command"], 0), 7)
        self.assertTrue((self.root / "locks" / "build-2.lock").is_file())
        self.assertFalse((self.root / "locks" / "build-3.lock").exists())
        self.assertEqual(run.call_args.args[0], ["build-command"])
        self.assertEqual(len(run.call_args.kwargs["pass_fds"]), 1)

    @patch("ah.locks._screen_locked", side_effect=[False, True])
    @patch("ah.locks.subprocess.run")
    def test_qa_rechecks_screen_after_acquisition(self, run, screen):
        with self.assertRaisesRegex(ValueError, "screen state: locked"):
            locks.run("qa", "lintel", ["qa-command"], 0)
        self.assertEqual(screen.call_count, 2)
        run.assert_not_called()
        with (self.root / "locks" / "qa.lock").open() as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @patch("ah.locks._screen_locked", return_value=None)
    @patch("ah.locks.subprocess.run", return_value=subprocess.CompletedProcess([], 0))
    def test_unknown_screen_is_refused_when_config_requires_it(self, run, screen):
        with self.assertRaisesRegex(ValueError, "screen state: unknown"):
            locks.run("qa", "lintel", ["qa-command"], 0)
        run.assert_not_called()
        screen.reset_mock()
        (self.root / "ah-local.toml").write_text("[repos.lintel.qa]\nrequire_unlocked_screen=false\n")
        self.assertEqual(locks.run("qa", "lintel", ["qa-command"], 0), 0)
        screen.assert_not_called()

    @patch("ah.locks._screen_locked", return_value=False)
    def test_qa_uses_legacy_global_lock(self, _):
        with locks.state_lock("qa"):
            with self.assertRaises(TimeoutError):
                locks.run("qa", "lintel-web", ["qa-command"], 0)
