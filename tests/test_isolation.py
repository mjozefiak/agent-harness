"""The test suite must never reach the owner's world: no inherited HC_*/AH_* variables, no live
terminal, Keychain, agent client or network."""
import fcntl
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from ah.meters import anthropic
from support import DEAD_PORT, GUARD, FakeHc, IsolatedTest, forbid_real

_CHILD = """import os, shutil, urllib.request
print(shutil.which("security"))
print(os.environ["HOME"])
try:
    urllib.request.urlopen("http://192.0.2.1/", timeout=5)
except OSError as exc:
    print(type(getattr(exc, "reason", exc)).__name__)
"""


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

    # These tests start nothing real even when the isolation they check is broken: the refusal is
    # asked of `forbid_real`, and what is really started is this Python under a forbidden name.

    def test_the_real_programs_are_refused(self):
        installed = {"security": "/usr/bin/security", "hc": "~/.local/bin/hc", **GUARD.clients}
        for name, location in installed.items():
            # As the owner's machine names them: HOME is another directory by now.
            real = location.replace("~", str(GUARD.home), 1)
            with self.subTest(real=real):
                with self.assertRaisesRegex(AssertionError, f"real {Path(real).name}"):
                    forbid_real([real, "send", "t31p", "DONE"])

    def test_starting_a_forbidden_program_raises_even_through_a_link(self):
        link = self.root / "security"
        link.symlink_to(sys.executable)
        for start in (subprocess.run, subprocess.Popen):
            with self.subTest(start=start.__name__), self.assertRaisesRegex(AssertionError, "real security"):
                start([str(link), "-c", "pass"])

    def test_the_keychain_is_a_stand_in_that_knows_nothing(self):
        self.assertNotEqual(Path.home(), GUARD.home)
        # Checked first: the meter must not be asked while `security` could be the real one.
        stand_in = Path(shutil.which("security")).resolve()
        self.assertTrue(stand_in.is_relative_to(Path(tempfile.gettempdir()).resolve()), stand_in)
        meter = anthropic.read(None)
        self.assertFalse(meter.ok)
        self.assertEqual(meter.error, "keychain entry missing (Claude Code-credentials)")

    def test_nothing_outside_this_machine_can_be_reached(self):
        for address in (("192.0.2.1", 443), ("127.0.0.1", DEAD_PORT)):
            with self.subTest(address=address), socket.socket() as sock:
                sock.settimeout(5)
                with self.assertRaisesRegex(AssertionError, "reach the network"):
                    sock.connect(address)

    def test_a_child_process_inherits_the_isolation(self):
        out = subprocess.run([sys.executable, "-c", _CHILD], capture_output=True, text=True, timeout=30, check=True)
        security, home, refusal = out.stdout.split()
        self.assertNotEqual(security, "/usr/bin/security")
        self.assertTrue(Path(security).is_file())
        self.assertNotEqual(Path(home), GUARD.home)
        self.assertEqual(refusal, "ConnectionRefusedError")

    def test_every_test_file_loads_the_isolation(self):
        # A file run on its own imports nothing else, so each one has to.
        missing = [path.name for path in sorted(Path(__file__).parent.glob("test_*.py"))
                   if not any(line.startswith(("from support ", "from tests.support ", "from tests import support"))
                              for line in path.read_text().splitlines())]
        self.assertEqual(missing, [])

    def test_the_stand_ins_state_is_never_read_half_written(self):
        hc = FakeHc(self.root)
        hc.add("t1")
        whole = hc.state_file.read_text()
        with hc.state_file.open("r+") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX)
            writer.truncate()  # where the stand-in is between emptying the file and writing it
            read = []
            reader = threading.Thread(target=lambda: read.append(hc.terminals))
            reader.start()
            reader.join(0.2)
            self.assertTrue(reader.is_alive(), "read the state while it was being written")
            writer.write(whole)
        reader.join(10)
        self.assertEqual(list(read[0]), ["t1"])

    def test_a_stand_in_hc_in_a_temporary_directory_is_allowed(self):
        fake = self.root / "bin" / "hc"
        fake.parent.mkdir()
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
        self.assertEqual(subprocess.run([str(fake)]).returncode, 0)
