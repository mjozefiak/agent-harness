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
