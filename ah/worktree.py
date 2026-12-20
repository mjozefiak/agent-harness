from ._stub import register_pending


def register(subparsers):
    register_pending(subparsers, "worktree")
