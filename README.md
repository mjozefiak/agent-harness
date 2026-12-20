# agent-harness

Deterministic tooling for running coding agents (Claude Code, Codex, Antigravity/Gemini, OpenCode Go) under `hc` (herdr-core): one launch gate, subscription-limit guard, run state, ledger, cleanup, supervisor.

Design: [docs/HARNESS-v3.md](docs/HARNESS-v3.md) (Polish). Code lives here; runtime state stays in `~/.lintel-agents` (never committed).
