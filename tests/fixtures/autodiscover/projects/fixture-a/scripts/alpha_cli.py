"""Alpha fixture CLI."""
import argparse


def main() -> int:
    p = argparse.ArgumentParser(description="Alpha tool")
    sub = p.add_subparsers()
    sub.add_parser("one")
    sub.add_parser("two")
    p.parse_args()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
