"""Shared placeholder until a command module installs its own handler."""
import sys


def register_pending(subparsers, name):
    subparsers.add_parser(name).set_defaults(func=_pending, pending=True)


def _pending(args):
    print("not implemented yet (W2/W3/W4)", file=sys.stderr)
    return 2
