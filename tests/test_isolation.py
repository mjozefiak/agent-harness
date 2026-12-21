"""The test suite must never reach a live terminal: no inherited HC_*/AH_* variables, no real `hc`."""
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

from support import IsolatedTest, _REAL_HC, forbid_real_hc


class IsolationTests(IsolatedTest):
    def test_no_session_variable_of_the_caller_reaches_a_test(self):
        leaked = sorted(key for key in os.environ if key.startswith(("HC_", "AH_"))
                        and key not in ("AH_STATE_DIR", "AH_CONFIG_DIR"))
        self.assertEqual(leaked, [])
        self.assertEqual(Path(os.environ["AH_STATE_DIR"]), self.root)
        self.assertTrue(Path(os.environ["AH_CONFIG_DIR"]).is_relative_to(self.root))

    def test_the_callers_terminal_is_not_inherited_even_when_the_runner_has_one(self):
        # What the base class does to a polluted environment, shown on a copy of one.
        polluted = {**os.environ, "HC_TERMINAL_ID": "t31p", "HC_SOCKET": "/tmp/hc.sock", "AH_ATTEMPT_ID": "a_x"}
        with patch.dict(os.environ, polluted, clear=True):
            IsolatedTest.setUp(self)  # a second, nested isolation as every test starts with
            self.assertNotIn("HC_TERMINAL_ID", os.environ)
            self.assertNotIn("HC_SOCKET", os.environ)
            self.assertNotIn("AH_ATTEMPT_ID", os.environ)

    def test_the_real_hc_cannot_be_started(self):
        for real in sorted(_REAL_HC) + [Path(os.path.expanduser("~/.local/bin/hc"))]:
            with self.subTest(real=str(real)):
                with self.assertRaisesRegex(AssertionError, "real hc"):
                    forbid_real_hc([str(real), "send", "t31p", "DONE"])
                with self.assertRaisesRegex(AssertionError, "real hc"):
                    subprocess.run([str(real), "ls"])
                with self.assertRaisesRegex(AssertionError, "real hc"):
                    subprocess.Popen([str(real), "events"])

    def test_a_stand_in_hc_in_a_temporary_directory_is_allowed(self):
        fake = self.root / "bin" / "hc"
        fake.parent.mkdir()
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
        self.assertEqual(subprocess.run([str(fake)]).returncode, 0)
