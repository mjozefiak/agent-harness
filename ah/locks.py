"""Local locks shared by the lifecycle commands and legacy build/QA wrappers."""
import argparse
import fcntl
import math
import os
import re
import subprocess
import time
from contextlib import ExitStack, contextmanager

from . import config, paths, state


def _directory():
    root = paths.state_dir() / "locks"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


@contextmanager
def state_lock(name):
    with (_directory() / (name + ".lock")).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _screen_locked():
    try:
        proc = subprocess.run(["ioreg", "-n", "Root", "-d1"], text=True,
                              capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode:
        return None
    states = set(re.findall(r'"IOConsoleLocked"\s*=\s*(Yes|No)', proc.stdout))
    return {"Yes"} == states if len(states) == 1 else None


def _check_screen():
    locked = _screen_locked()
    if locked is not False:
        state = "locked" if locked else "unknown"
        raise ValueError(f"QA requires an unlocked screen (screen state: {state})")


def _acquire(handles, timeout):
    deadline = time.monotonic() + timeout
    while True:
        for handle in handles:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return handle
            except BlockingIOError:
                continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("lock wait timed out")
        time.sleep(min(0.25, remaining))


def _settings(kind, repo):
    settings = config.load()["repos"].get(repo)
    if settings is None:
        raise ValueError(f"unknown repo: {repo}")
    if kind == "build":
        return [f"build-{i}.lock" for i in range(1, settings["build_slots"] + 1)], False
    if kind != "qa":
        raise ValueError("lock kind must be qa or build")
    qa = settings["qa"]
    name = qa["lock"]
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) is None:
        raise ValueError("QA lock must be a basename")
    filename = "qa.lock" if name == "lintel-qa-lock" else f"qa-{name}.lock"
    return [filename], qa["require_unlocked_screen"]


def run(kind: str, repo: str, command: list[str], timeout: float = 3600,
        dry_run: bool = False) -> int:
    if not command:
        raise ValueError("a command is required after --")
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("lock timeout must be a finite nonnegative number")
    if dry_run:
        filenames, screen_required = _settings(kind, repo)
        screen = "not required"
        if screen_required:
            screen = {True: "locked", False: "unlocked", None: "unknown"}[_screen_locked()]
        print(f"locks={','.join(filenames)} screen={screen} timeout={timeout:g}s")
        return 0
    with hold(kind, repo, timeout, command[0]):
        return execute(command)


def available(kind, repo):
    """Probe the same slots without waiting or rewriting owner metadata."""
    filenames, _ = _settings(kind, repo)
    root = _directory()
    with ExitStack() as stack:
        handles = [stack.enter_context((root / name).open("a+")) for name in filenames]
        try:
            _acquire(handles, 0)
        except TimeoutError:
            return False
        return True


@contextmanager
def hold(kind, repo, timeout, program):
    """Hold a slot across preparation and execution of a command."""
    filenames, screen_required = _settings(kind, repo)
    if screen_required:
        _check_screen()
    root = _directory()
    with ExitStack() as stack:
        handles = [stack.enter_context((root / name).open("a+")) for name in filenames]
        owner = _acquire(handles, timeout)
        if screen_required:
            _check_screen()
        # For diagnosing a stuck slot: who holds it and what it runs.
        owner.seek(0)
        owner.truncate()
        program = re.sub(r"[^a-zA-Z0-9._+-]", "_", os.path.basename(program))
        owner.write(f"pid={os.getpid()} program={program} time={state.now()}\n")
        owner.flush()
        yield


def execute(command, *, timeout=None):
    try:
        # A daemon started by the child must not keep the lock.
        code = subprocess.run(command, close_fds=True, timeout=timeout).returncode
    except OSError as exc:
        raise ValueError("could not execute locked command") from exc
    return code if code >= 0 else 128 - code


def _handle(args):
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        args.lock_parser.error("a command is required after --")
    return run(args.kind, args.repo, command, args.timeout, args.dry_run)


def register(subparsers):
    parser = subparsers.add_parser("lock", help="run a command under a QA or build lock")
    kinds = parser.add_subparsers(dest="kind", required=True)
    for kind in ("qa", "build"):
        cmd = kinds.add_parser(kind)
        cmd.add_argument("--repo", default="lintel")
        cmd.add_argument("--timeout", type=float, default=3600)
        cmd.add_argument("--dry-run", action="store_true")
        cmd.add_argument("command", nargs=argparse.REMAINDER)
        cmd.set_defaults(func=_handle, lock_parser=cmd)
