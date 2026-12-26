"""The test suite must never reach the owner's world: no inherited HC_*/AH_* variables, no live
terminal, Keychain, agent client or network."""
import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path
from unittest.mock import patch

from ah.meters import anthropic, common  # before `support`, which must cope with that
from support import (DEAD_PORT, GUARD, OWNER_HOME, FakeHc, IsolatedTest, _isolated_environment,
                     _real_programs, forbid_real)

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

    def test_every_service_is_refused_by_its_name(self):
        for name in ("hc", "security", "agy", "claude", "codex", "opencode", "gh", "linear"):
            link = self.root / name
            link.symlink_to(sys.executable)
            with self.subTest(name), self.assertRaisesRegex(AssertionError, f"real {name}"):
                forbid_real([str(link)])

    def test_the_configured_programs_are_known_even_when_not_installed(self):
        with patch.object(shutil, "which", return_value=None):
            clients, real = _real_programs(GUARD.home)
        self.assertLessEqual({"gh", "hc", "claude", "codex", "agy", "opencode", "linear"}, set(clients))
        for location in [*clients.values(), "/usr/bin/security", "~/.local/bin/hc"]:
            with self.subTest(location):
                self.assertIn(Path(os.path.realpath(location.replace("~", str(GUARD.home), 1))), real)

    def test_a_program_is_looked_for_where_the_child_would_look(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "security").symlink_to(sys.executable)
        with self.assertRaisesRegex(AssertionError, "real security"):
            forbid_real(["security"], {"PATH": str(elsewhere)})
        with patch.object(os, "defpath", str(elsewhere)):
            for env in ({}, {"HOME": str(self.root)}):
                with self.subTest(env=env), self.assertRaisesRegex(AssertionError, "real security"):
                    forbid_real(["security"], env)

    def test_the_owners_tokens_proxies_and_client_settings_are_dropped(self):
        owner = dict.fromkeys(("GH_TOKEN", "LINEAR_API_KEY", "NO_PROXY", "no_proxy", "ftp_proxy", "HTTPS_PROXY",
                               "CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"), "*")
        clean = _isolated_environment({**owner, "PATH": "/bin", "LANG": "C"}, Path("/owner"), Path("/empty"),
                                      Path("/stubs"))
        dead = dict.fromkeys(("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"),
                             f"http://127.0.0.1:{DEAD_PORT}")
        self.assertEqual(clean, {"PATH": f"/stubs{os.pathsep}/bin", "LANG": "C", "HOME": "/empty",
                                 OWNER_HOME: "/owner", **dead})

    def test_meters_imported_first_still_go_to_the_dead_proxy(self):
        proxies = [h.proxies for h in common._OPENER.handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual([set(p.values()) for p in proxies], [{f"http://127.0.0.1:{DEAD_PORT}"}])

    def test_a_failed_isolation_stops_every_later_import(self):
        # A copy of this support beside a configuration it cannot read.
        copy = self.root / "copy"
        (copy / "tests").mkdir(parents=True)
        (copy / "config").mkdir()
        shutil.copy(Path(__file__).parent / "support.py", copy / "tests")
        (copy / "config" / "providers.toml").write_text("[broken")
        child = """for _ in range(2):
    try:
        import support
        print("loaded")
    except Exception as exc:
        print(type(exc).__name__)
"""
        out = subprocess.run([sys.executable, "-c", child], cwd=copy / "tests", capture_output=True, text=True,
                             timeout=30, check=True)
        self.assertEqual(out.stdout.split(), ["TOMLDecodeError", "RuntimeError"])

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
                with self.assertRaisesRegex(AssertionError, "reach the network"):
                    sock.connect_ex(address)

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

    def test_a_change_of_the_stand_ins_state_waits_for_a_reader(self):
        hc = FakeHc(self.root)
        with hc.state_file.open() as reader:
            fcntl.flock(reader, fcntl.LOCK_SH)
            writer = threading.Thread(target=lambda: hc.set(down=True))
            writer.start()
            writer.join(0.2)
            self.assertTrue(writer.is_alive(), "changed the state while it was being read")
        writer.join(10)
        self.assertTrue(json.loads(hc.state_file.read_text())["down"])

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
