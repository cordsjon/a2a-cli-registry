"""Gamma fixture CLI."""
import argparse


def main() -> int:
    p = argparse.ArgumentParser(description="Gamma tool")
    p.parse_args()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
