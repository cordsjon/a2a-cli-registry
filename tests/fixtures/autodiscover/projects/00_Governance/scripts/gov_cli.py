"""Governance fixture CLI, for the post-commit hook argv contract."""
import argparse


def main() -> int:
    p = argparse.ArgumentParser(description="Gov tool")
    p.parse_args()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
