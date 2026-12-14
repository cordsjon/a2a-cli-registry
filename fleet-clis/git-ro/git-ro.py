#!/usr/bin/env python3
"""git-ro: read-only shell wrapper for the Hermes gateway agent (skeleton).

Policy, path checks and the exit contract live in ../shellutil/guard.py. Standard
library only; runs without PYTHONPATH, so it puts its own shellutil dir on sys.path.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "shellutil"))

import guard  # noqa: E402

SYNOPSIS = "usage: git-ro.py <status|log|diff|show|branch> --repo <path> [options] [revision ...] [-- <path> ...]"


def main(argv):
    try:
        return guard.skeleton_main(argv, SYNOPSIS)
    except Exception as exc:  # the one broad handler of the exit contract: a wrapper-side
        # failure must never surface as the tool's own exit 1 (a traceback's exit code)
        sys.stderr.write(f"refused: internal\n{type(exc).__name__}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
