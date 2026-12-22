"""The CLI owns argument parsing. Command modules register their own handlers."""
import argparse
import json
import pprint
import sqlite3
import sys
from collections import deque

from . import retry, supervisor
from . import (account, budget, commit, config, decisions, disk, done, launch, ledger,
               linear_bridge, locks, notify, paths, qa_package, questions, queue, reap,
               state, usage, wait, worktree)


def _config(args):
    cfg = config.load()
    if args.action == "validate":
        print("OK")
    elif args.json:
        print(json.dumps(cfg, indent=2, ensure_ascii=False))
    else:
        pprint.pprint(cfg, sort_dicts=False)


def _state(args):
    if args.action == "init":
        state.init()
        print(paths.database())
    elif args.action == "ls":
        print("ATTEMPT\tRUN\tTASK\tNAME\tSTATUS\tTERMINAL")
        for a in state.attempts(active=args.active):
            print(a["attempt_id"], a["run_id"], a["task_id"], a["name"],
                  a["status"], a["terminal"] or "-", sep="\t")
    else:
        attempt = state.find_attempt(args.identifier)
        if attempt is None:
            raise state.StateError(f"unknown attempt {args.identifier}")
        print(json.dumps(attempt, indent=2, ensure_ascii=False))


def _ledger(args):
    if args.action == "tail":
        for event in deque(ledger.read(), maxlen=args.n):
            print(json.dumps(event, ensure_ascii=False))
    else:
        effort = ["EFFORT"] if args.by_effort else []
        print("ROLE", "PROVIDER", "MODEL", *effort, "STARTS", "TIMED", "SECONDS", "OUTCOMES", sep="\t")
        for row in ledger.stats(args.since, by_effort=args.by_effort):
            outcomes = " ".join(f"{k}={v}" for k, v in sorted(row["outcomes"].items()))
            print(row["role"], row["provider"], row["model"],
                  *([row["effort"]] if args.by_effort else []), row["starts"], row["timed"],
                  round(row["seconds"], 3) if row["timed"] else "-", outcomes or "-", sep="\t")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="ah")
    commands = parser.add_subparsers(required=True)

    def group(name, handler):
        cmd = commands.add_parser(name)
        cmd.set_defaults(func=handler)
        return cmd.add_subparsers(dest="action", required=True)

    cfg = group("config", _config)
    cfg.add_parser("show").add_argument("--json", action="store_true")
    cfg.add_parser("validate")
    db = group("state", _state)
    db.add_parser("init")
    db.add_parser("ls").add_argument("--active", action="store_true")
    db.add_parser("show").add_argument("identifier", metavar="ATTEMPT_ID_OR_NAME")
    log = group("ledger", _ledger)
    log.add_parser("tail").add_argument("-n", type=int, default=10)
    stats = log.add_parser("stats")
    stats.add_argument("--since", metavar="ISO_DATE_OR_TIME")
    stats.add_argument("--by-effort", action="store_true")

    for module in (launch, usage, budget, account, done, commit, wait, reap, worktree,
                   notify, disk, locks, linear_bridge, queue, decisions, questions, qa_package):
        module.register(commands)
    retry.register(commands)
    supervisor.register(commands)
    args, extra = parser.parse_known_args(argv)
    if extra and not getattr(args, "pending", False):
        parser.error("unrecognized arguments: " + " ".join(extra))
    try:
        return args.func(args) or 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"ah: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
