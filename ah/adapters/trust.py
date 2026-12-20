"""Add trust records for checked launch directories."""
import fcntl
import json
import os
import tempfile
import tomllib
from pathlib import Path


class TrustError(ValueError):
    pass


def _json_trust(raw, cwd, agy):
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError
    if agy:
        workspaces = data.setdefault("trustedWorkspaces", [])
        if not isinstance(workspaces, list) or not all(isinstance(p, str) for p in workspaces):
            raise TypeError
        if cwd in workspaces:
            return None
        workspaces.append(cwd)
    else:
        projects = data.setdefault("projects", {})
        if not isinstance(projects, dict):
            raise TypeError
        project = projects.setdefault(cwd, {})
        if not isinstance(project, dict):
            raise TypeError
        if project.get("hasTrustDialogAccepted") is True:
            return None
        if "hasTrustDialogAccepted" in project:
            raise TrustError("Claude already has a non-trusted entry for this directory")
        project["hasTrustDialogAccepted"] = True
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()


def _toml_trust(raw, cwd):
    data = tomllib.loads(raw.decode())
    projects = data.get("projects", {})
    project = projects.get(cwd) if isinstance(projects, dict) else None
    if isinstance(project, dict) and project.get("trust_level") == "trusted":
        return None
    if isinstance(project, dict) and "trust_level" in project:
        raise TrustError("Codex already has a non-trusted entry for this directory")

    # Keep comments and formatting. Validate the entire edit before writing.
    field = b'trust_level = "trusted"\n'
    if project is None:
        quoted = json.dumps(cwd, ensure_ascii=False)
        updated = raw + f'\n[projects.{quoted}]\n'.encode() + field
    else:
        lines = raw.splitlines(keepends=True)
        for index, line in enumerate(lines):
            if not line.lstrip().startswith(b"["):
                continue
            try:
                header = tomllib.loads(line.decode())
            except tomllib.TOMLDecodeError:
                continue
            if header == {"projects": {cwd: {}}}:
                lines[index] = line.rstrip(b"\r\n") + b"\n" + field
                updated = b"".join(lines)
                break
        else:
            raise TypeError("no standalone project table to extend")
    data.setdefault("projects", {}).setdefault(cwd, {})["trust_level"] = "trusted"
    if tomllib.loads(updated.decode()) != data:
        raise TypeError
    return updated


def _atomic_write(path, data, *, check=False, expected=None):
    """Replace `path`, unless `check` is set and the file no longer has the bytes `expected`
    (None: the file must not exist).

    The comparison happens right before `os.replace`, which is the closest an unlocked
    writer can get to compare-and-swap. Returns False when the file changed.
    """
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if check:
            try:
                current = path.read_bytes()
            except FileNotFoundError:
                current = None
            if current != expected:
                return False
        os.replace(temp, path)
        return True
    finally:
        Path(temp).unlink(missing_ok=True)


_ATTEMPTS = 3


def prepare(client: str, cwd: Path, env: dict[str, str]) -> bool:
    """Return False when the format is unknown and a guarded UI check is needed.

    Live clients rewrite their own settings without taking our lock, so a change between
    reading and replacing is retried from a fresh read up to three times.
    """
    home = Path.home()
    if client in {"claude", "claude-go"}:
        location = Path(env.get("CLAUDE_CONFIG_DIR", str(home))) / ".claude.json"
    elif client == "codex":
        location = home / ".codex/config.toml"
    elif client == "agy":
        location = home / ".gemini/antigravity-cli/settings.json"
    else:
        # TODO: Confirm OpenCode's trust store before adding a writer.
        return False

    path = location.resolve()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with path.with_name(path.name + ".ah-trust.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for _ in range(_ATTEMPTS):
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                raw = None
            try:
                if client == "codex":
                    updated = _toml_trust(raw or b"", str(cwd))
                else:
                    updated = _json_trust(raw if raw is not None else b"{}", str(cwd), client == "agy")
            except TrustError:
                raise
            except (ValueError, TypeError, AttributeError):
                return False
            if updated is None:
                return True
            if raw is not None:
                _atomic_write(path.with_name(path.name + ".ah-trust.bak"), raw)
            if _atomic_write(path, updated, check=True, expected=raw):
                return True
    raise TrustError("client trust settings keep changing concurrently; retry launch")
