import contextlib
import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import tomllib
import types
import unittest
import urllib.request
from multiprocessing import get_context
from pathlib import Path
from unittest.mock import patch

# What would reach a live terminal, the owner's Keychain, accounts or services.
SERVICES = ("hc", "security", "agy", "claude", "codex", "opencode", "gh", "linear")
DEAD_PORT = 9  # the proxy every child process gets: nothing listens there
OWNER_HOME = "TEST_OWNER_HOME"  # set once the environment is isolated (not `AH_*`: tests drop those)
_TEMP = Path(tempfile.gettempdir()).resolve()


def _real_programs(home):
    """The configured client paths, and where the real `SERVICES` live for the owner of `home`."""
    config = Path(__file__).parents[1] / "config"
    clients = tomllib.loads((config / "providers.toml").read_text())["clients"]
    clients["linear"] = tomllib.loads((config / "policy.toml").read_text())["bridge"]["linear_cli"]
    # Listed by path too, so a refusal does not depend on what this machine has installed.
    found = ["/usr/bin/security", "~/.local/bin/hc", *clients.values(), *filter(None, map(shutil.which, SERVICES))]
    real = {Path(os.path.realpath(item.replace("~", str(home), 1))) for item in found}
    # A stand-in found on an inherited PATH is not a real program.
    return clients, {item for item in real if not item.is_relative_to(_TEMP)}


def _isolated_environment(env, owner_home, home, stubs):
    """The owner's `env` without tokens, proxies and client settings, pointed away from their world."""
    clean = {key: value for key, value in env.items()
             if not (key.endswith(("_TOKEN", "_API_KEY")) or key.lower().endswith("_proxy")
                     or key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"))}
    clean.update({OWNER_HOME: str(owner_home), "HOME": str(home), "PATH": f"{stubs}{os.pathsep}{env['PATH']}"})
    for key in ("http_proxy", "https_proxy", "all_proxy"):
        clean[key] = clean[key.upper()] = f"http://127.0.0.1:{DEAD_PORT}"
    return clean


def _isolate_process():
    """Once per process that imports this: nothing a test starts or opens may reach the owner's world.

    The test run changes its environment, once: HOME becomes an empty directory, `security` a stand-in
    that knows nothing and every proxy a closed port. Child processes inherit all of it, and a test's
    worker that imports this again keeps the environment its test gave it. In each such process,
    starting one of the real `SERVICES` or connecting outside this machine raises."""
    inherited = os.environ.get(OWNER_HOME)
    home = Path(inherited) if inherited else Path.home()
    clients, real = _real_programs(home)

    root = None
    if not inherited:
        root = tempfile.TemporaryDirectory(prefix="ah-tests-")
        stubs, empty = Path(root.name) / "bin", Path(root.name) / "home"
        stubs.mkdir()
        empty.mkdir()
        (stubs / "security").write_text("#!/bin/sh\nexit 1\n")
        (stubs / "security").chmod(0o755)
        isolated = _isolated_environment(os.environ, home, empty, stubs)
        os.environ.clear()
        os.environ.update(isolated)
        # A test file may have imported the meters first: their opener kept the owner's proxies.
        common = sys.modules.get("ah.meters.common")
        if common:
            common._OPENER = urllib.request.build_opener(common._NoRedirect)

    run, popen = subprocess.run, subprocess.Popen

    def guarded_run(argv, *args, **kwargs):
        forbid_real(argv, kwargs.get("env"))
        return run(argv, *args, **kwargs)

    class GuardedPopen(popen):
        def __init__(self, argv, *args, **kwargs):
            forbid_real(argv, kwargs.get("env"))
            super().__init__(argv, *args, **kwargs)

    subprocess.run, subprocess.Popen = guarded_run, GuardedPopen

    def local_only(original):
        def connect(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                host, port = address[0], address[1]
                if port == DEAD_PORT or not (host in ("localhost", "::1") or host.startswith("127.")):
                    raise AssertionError(f"a test tried to reach the network: {host}:{port}")
            return original(sock, address)
        return connect

    socket.socket.connect = local_only(socket.socket.connect)
    socket.socket.connect_ex = local_only(socket.socket.connect_ex)
    return types.SimpleNamespace(home=home, real=real, clients=clients, root=root)


def forbid_real(argv, env=None):
    """Raise when `argv` would start one of `SERVICES` that is not a stand-in in a temporary directory."""
    program = argv[0] if isinstance(argv, (list, tuple)) and argv else argv
    if not isinstance(program, (str, os.PathLike)):
        return
    program = str(program)
    # With an `env` that names no PATH, the child's program is looked for in `os.defpath`, not in ours.
    path = env.get("PATH", os.defpath) if env is not None else None
    resolved = shutil.which(program, path=path) if os.sep not in program else program
    if resolved is None:
        return
    real = Path(os.path.realpath(resolved))
    name = Path(program).name
    # A client is often a link to a file named after its version, so the asked name counts too.
    if real in GUARD.real or ({name, real.name} & set(SERVICES) and real.exists()
                              and not real.is_relative_to(_TEMP)):
        raise AssertionError(f"a test tried to run the real {name}: {real}")


# This module is imported both as `support` and as `tests.support`: isolate once. A failure is kept,
# so no later import lets tests run in a process that is not isolated.
if not hasattr(subprocess, "ah_test_guard"):
    try:
        subprocess.ah_test_guard = _isolate_process()
    except BaseException as exc:
        subprocess.ah_test_guard = exc
        raise
if isinstance(subprocess.ah_test_guard, BaseException):
    raise RuntimeError("the test isolation failed, so no test may run") from subprocess.ah_test_guard
GUARD = subprocess.ah_test_guard


APPLY_DISABLED = "reap apply disabled until Block B (see docs/FOLLOWUPS.md)"
apply_disabled = unittest.skip(APPLY_DISABLED)


class IsolatedTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        # Nothing of the caller's session (HC_TERMINAL_ID, HC_SOCKET, AH_ATTEMPT_ID, ...) may leak
        # into a test: it would address live terminals. A test sets what it needs itself.
        env = {key: value for key, value in os.environ.items() if not key.startswith(("HC_", "AH_"))}
        env.update(AH_STATE_DIR=str(self.root), AH_CONFIG_DIR=str(self.root / "agent-harness-config"))
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.local_toml = self.root / "agent-harness-config" / "local.toml"
        self.local_toml.parent.mkdir(mode=0o700)

    def race(self, worker):
        ctx = get_context("spawn")
        barrier = ctx.Barrier(2, timeout=15)
        processes = [ctx.Process(target=worker, args=(barrier, i)) for i in range(2)]
        for p in processes:
            p.start()
        for p in processes:
            p.join(30)
            if p.is_alive():
                p.terminate()
                p.join()
        self.assertEqual([p.exitcode for p in processes], [0, 0])


_FAKE_HC = r'''#!{python}
"""Stand-in for herdr-core `hc`, with the observed 0.1.23 shapes: `ls` rows have no labels and a
flat string status; `get` has labels and a structured status; a missing terminal exits 3."""
import fcntl, json, os, sys, time

path = os.environ["FAKE_HC_STATE"]
args = sys.argv[1:]


def load(handle):
    handle.seek(0)
    return json.loads(handle.read() or "{{}}")


def store(handle, data):
    handle.seek(0)
    handle.truncate()
    handle.write(json.dumps(data))
    handle.flush()


def option(flag, n=1, repeat=False):
    found = []
    i = 0
    while i < len(args):
        if args[i] == "--":
            break
        if args[i] == flag:
            found.append(args[i + 1] if n else True)
            i += n
        i += 1
    return found if repeat else (found[0] if found else None)


def labels_wanted():
    pairs = [item.partition("=")[::2] for item in option("--label", repeat=True)]
    return dict(pairs)


def find(data, ref):
    terminals = data["terminals"]
    if ref in terminals:
        return ref
    return next((a for a, t in terminals.items() if t.get("name") == ref), None)


def missing(ref):
    print(json.dumps({{"error": {{"hint": "see `hc ls --all`", "kind": "not_found",
                                   "message": f'no terminal "{{ref}}"'}}}}))
    sys.exit(3)


with open(path, "r+") as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    data = load(handle)
    data.setdefault("terminals", {{}})
    data.setdefault("calls", []).append(args)
    cmd = args[0]
    rc = 0
    if data.get("down"):
        store(handle, data)
        sys.exit(5)
    if cmd == "ls":
        want = labels_wanted()
        rows = []
        for address, t in data["terminals"].items():
            if t["state"] == "finished" and "--all" not in args:
                continue
            if any(t.get("labels", {{}}).get(k) != v for k, v in want.items()):
                continue
            row = {{"address": address, "agent": t.get("agent", "claude-code"), "cwd": t.get("cwd", "/"),
                   "state": t["state"], "turn": 1, "where": "x"}}
            if t.get("status"):
                row["status"] = t["status"]["state"]
            if t.get("name"):
                row["name"] = t["name"]
            rows.append(row)
        print(json.dumps({{"hidden_finished": 0, "terminals": rows}}))
    elif cmd == "get":
        ref = next(a for a in args[1:] if not a.startswith("--"))
        address = find(data, ref)
        if address is None:
            missing(ref)
        t = data["terminals"][address]
        print(json.dumps({{"address": address, "name": t.get("name"), "labels": t.get("labels", {{}}),
                          "state": t["state"], "status": t.get("status"), "cwd": t.get("cwd", "/"),
                          "foreground": t.get("foreground", {{"cwd": t.get("cwd", "/")}}),
                          "exit_code": t.get("exit_code")}}))
    elif cmd in ("kill", "rm", "read", "send", "keys", "wait"):
        refs, skip = [], False
        for a in args[1:]:
            if skip:
                skip = False
            elif a in ("--lines", "--timeout"):
                skip = True
            elif not a.startswith("--"):
                refs.append(a)
        ref = refs[0]
        if cmd == "send" and data.get("send_fail"):
            store(handle, data)
            sys.exit(1)
        address = find(data, ref)
        if address is None:
            missing(ref)
        t = data["terminals"][address]
        if cmd == "kill":
            t["state"], t["exit_code"] = "finished", 143
        elif cmd == "rm":
            del data["terminals"][address]
        elif cmd == "read":
            print(t.get("screen", ""))
        elif cmd == "send":
            data.setdefault("sent", []).append([address, refs[1]])
            print(json.dumps({{"sent": True, "turn": 1}}))
        elif cmd == "wait":
            print(json.dumps({{"status": (t.get("status") or {{}}).get("state")}}))
    elif cmd == "run":
        name = option("--name")
        fail = data.get("run_fail")
        if fail == "exit":
            store(handle, data)
            sys.stderr.write("boom")
            sys.exit(2)
        if fail == "timeout":
            data["next"] = data.get("next", 100) + 1
            address = "t%d" % data["next"]
            data["terminals"][address] = {{"name": name, "state": "live", "status": {{"state": "working"}},
                                          "labels": labels_wanted(), "cwd": option("--cwd")}}
            store(handle, data)
            sys.exit(124)
        data["next"] = data.get("next", 100) + 1
        address = "t%d" % data["next"]
        data["terminals"][address] = {{"name": name, "state": "live", "status": {{"state": "working"}},
                                      "labels": labels_wanted(), "cwd": option("--cwd"),
                                      "argv": args[args.index("--") + 1:]}}
        print(json.dumps({{"address": address, "name": name}}))
    elif cmd == "events":
        store(handle, data)
        fcntl.flock(handle, fcntl.LOCK_UN)
        while True:
            time.sleep(0.2)
    store(handle, data)
    sys.exit(rc)
'''


class FakeHc:
    """A fake `hc` on PATH. Tests set terminals with `add` and inspect `calls`/`sent`."""

    def __init__(self, root):
        import stat
        import sys
        self.dir = Path(root) / "fake-hc-bin"
        self.dir.mkdir()
        self.state_file = self.dir / "state.json"
        self.state_file.write_text(json.dumps({"terminals": {}}))
        script = self.dir / "hc"
        script.write_text(_FAKE_HC.format(python=sys.executable))
        script.chmod(script.stat().st_mode | stat.S_IXUSR)

    def environ(self):
        return {"PATH": f"{self.dir}{os.pathsep}{os.environ['PATH']}", "FAKE_HC_STATE": str(self.state_file)}

    def _data(self):
        # Under the stand-in's lock: it empties the file before it writes it again.
        with self.state_file.open() as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            return json.loads(handle.read())

    @contextlib.contextmanager
    def _changed(self):
        """The state to change, read and written back under that lock, so no call of the stand-in is lost."""
        with self.state_file.open("r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            data = json.loads(handle.read())
            yield data
            handle.seek(0)
            handle.truncate()
            handle.write(json.dumps(data))

    def add(self, address, *, attempt=None, labels=None, status="working", kind=None, state="live",
            name=None, cwd="/", screen="", foreground_cwd=None):
        labels = dict(labels or {})
        if attempt:
            labels["ah.attempt"] = attempt
        entry = {"labels": labels, "state": state, "name": name, "cwd": cwd, "screen": screen,
                 "status": None if status is None else {"app": "claude-code", "state": status}}
        if kind:
            entry["status"]["kind"] = kind
        if foreground_cwd:
            entry["foreground"] = {"cwd": foreground_cwd}
        with self._changed() as data:
            data["terminals"][address] = entry

    def update(self, address, **fields):
        with self._changed() as data:
            data["terminals"][address].update(fields)

    def set(self, **flags):
        with self._changed() as data:
            data.update(flags)

    @property
    def terminals(self):
        return self._data()["terminals"]

    @property
    def calls(self):
        return self._data().get("calls", [])

    @property
    def sent(self):
        return self._data().get("sent", [])

    def called(self, command):
        return [call for call in self.calls if call[0] == command]


class HcTest(IsolatedTest):
    """IsolatedTest plus a fake `hc`: first on PATH, and the configured `clients.hc`.

    `ah` starts `hc` only by its `[clients]` path, so the fake is wired in through
    ah-local.toml. Tests that need other local settings write them with `local_config`."""

    def setUp(self):
        super().setUp()
        self.hc = FakeHc(self.root)
        env = patch.dict(os.environ, self.hc.environ())
        env.start()
        self.addCleanup(env.stop)
        self.local_config()

    def local_config(self, text=""):
        self.local_toml.write_text(f'{text}\n[clients]\nhc = "{self.hc.dir / "hc"}"\n')
