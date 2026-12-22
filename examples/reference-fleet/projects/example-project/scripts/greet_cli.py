"""Example CLI for the reference fleet's autodiscover block.

`autodiscover` finds this file because it lives under `scripts/` and because
reading its AST shows the two things the scanner requires: an argument parser
and an `if __name__ == "__main__"` guard. The scanner never imports or runs
it — a watch job that imported a candidate would execute module-level code
from every file it walked.

Finding it only produces a `cli_proposal` row. Nothing an agent can reach
reads that table; `a2a-cli-registry proposals --approve` does the rest.
"""
import argparse


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Greet someone: the reference fleet's example CLI.")
    parser.add_argument("name", help="who to greet")
    args = parser.parse_args()
    print(f"hello, {args.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
