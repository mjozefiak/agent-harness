"""Resolve local paths at call time so tests and callers can isolate state."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config"


def state_dir() -> Path:
    return Path(os.environ.get("AH_STATE_DIR") or "~/.lintel-agents").expanduser().resolve()


def database() -> Path:
    return state_dir() / "state.db"


def ledger() -> Path:
    return state_dir() / "ledger.jsonl"


def config_dir() -> Path:
    """Where the owner's local overrides live: never a directory an agent may write to."""
    return Path(os.environ.get("AH_CONFIG_DIR") or "~/.config/agent-harness").expanduser().resolve()


def local_config() -> Path:
    return config_dir() / "local.toml"


def legacy_local_config() -> Path:
    return state_dir() / "ah-local.toml"


def inbox() -> Path:
    """One writable directory per attempt for a sandboxed agent's `ah done`."""
    return state_dir() / "inbox"


def private() -> Path:
    """Launch manifests and other records the agent must never be able to write."""
    return state_dir() / "private"


def trash() -> Path:
    return state_dir() / "trash"


def protected_files() -> tuple[Path, ...]:
    """Everything `ah` trusts. No directory the agent can write may contain any of it."""
    state = state_dir()
    return (database(), Path(str(database()) + "-wal"), Path(str(database()) + "-shm"), ledger(),
            state / "accounts.json", state / "locks", state / "dispatch.lock", private(), trash(),
            legacy_local_config(), config_dir(), local_config())
