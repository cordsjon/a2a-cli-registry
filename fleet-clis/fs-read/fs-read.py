#!/usr/bin/env python3
"""fs-read: read-only shell wrapper for the Hermes gateway agent.

Surface (US-CLIREG-SHELLUTIL-04 AC-01): ls, find, head, tail and wc, each with a fixed
option allowlist; anything else refuses `option` with the token on a second stderr line.

Containment: every path operand is realpath-resolved (symlinks followed) and must lie
under a policy root and match no deny pattern; the tool receives the resolved path.
find runs as `find -P <resolved start> ...`, so it never follows symlinks, and each
result is re-checked the same way: results that fail are dropped. ls lists entries
unfiltered (names and metadata only); head, tail and wc refuse a denied path.

Policy, path checks and the exit contract live in ../shellutil/guard.py. Standard
library only; runs without PYTHONPATH, so it puts its own shellutil dir on sys.path.
"""
from __future__ import annotations  # --help runs on the system 3.9 (see test_guard)

import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "shellutil"))

import guard  # noqa: E402

SYNOPSIS = "usage: fs-read.py <ls|find|head|tail|wc> [options] <path> ..."
_TOKEN_BYTES = 200
_MAX_N = 2000
_MAX_DEPTH = 10
_DECIMAL_RE = re.compile(r"[0-9]+\Z")
_TRUNCATED_RE = re.compile(rb"\[truncated: \d+ lines / \d+ bytes omitted\]\Z")

_FLAGS = {"ls": {"-l", "-a", "-1"}, "wc": {"-l", "-w", "-c"}, "head": set(), "tail": set()}
_LINE_COUNT = {"head", "tail"}  # `-n N`, N a decimal <= _MAX_N


def _int_in(value: str, lo: int, hi: int) -> bool:
    return bool(_DECIMAL_RE.match(value)) and lo <= int(value) <= hi


def _refused_option(token: str) -> guard.Refused:
    """An `option` refusal names its first refused argv token on a second stderr line,
    sanitised and cut to 200 bytes at a UTF-8 character boundary, as git-ro's does."""
    clean = guard.sanitise(token.encode("utf-8", "replace"))
    cut = guard._utf8_cut(clean.encode("utf-8"), _TOKEN_BYTES).decode("utf-8")
    return guard.Refused("option", extra=[f"token: {cut}"])


def _parse_simple(sub: str, toks: list) -> tuple:
    """ls, head, tail, wc: allowlisted flags anywhere, every other token a path operand."""
    opts, paths, i = [], [], 0
    while i < len(toks):
        t = toks[i]
        if not t.startswith("-"):
            paths.append(t)
            i += 1
        elif t in _FLAGS[sub]:
            opts.append(t)
            i += 1
        elif t == "-n" and sub in _LINE_COUNT:
            if i + 1 < len(toks) and _int_in(toks[i + 1], 0, _MAX_N):
                opts += ["-n", toks[i + 1]]
                i += 2
            else:
                raise _refused_option(t if i + 1 >= len(toks) else f"{t} {toks[i + 1]}")
        else:
            raise _refused_option(t)
    if not paths:
        raise guard.Refused("usage")
    return opts, paths


def _parse_find(toks: list) -> tuple:
    """find: one start path first, then only -name/-iname P, -type f|d, -maxdepth N."""
    if not toks:
        raise guard.Refused("usage")
    if toks[0].startswith("-"):
        raise _refused_option(toks[0])  # -L, -H, -P and friends before the start
    start, preds, depth, i = toks[0], [], [], 1
    while i < len(toks):
        t = toks[i]
        value = toks[i + 1] if i + 1 < len(toks) else None
        if t in ("-name", "-iname") and value is not None:
            preds += [t, value]
        elif t == "-type" and value in ("f", "d"):
            preds += [t, value]
        elif t == "-maxdepth" and value is not None and _int_in(value, 0, _MAX_DEPTH):
            depth = [t, value]  # global option: placed before the tests below
        else:
            raise _refused_option(t)
        i += 2
    return start, depth + preds


def _keep_result(line: bytes, policy: guard.Policy) -> bool:
    try:
        guard.check_path(line.decode("utf-8", "replace"), policy)
    except guard.Refused:
        return False
    return True


def _filter_find(stdout: bytes, truncated: bool, policy: guard.Policy) -> bytes:
    """Drop find results that fail the deny or containment re-check. A truncation marker
    (the last line) counts find's raw output and passes through unchanged."""
    lines = stdout.split(b"\n")
    marker = None
    if truncated:
        while lines and lines[-1] == b"":
            lines.pop()
        if lines and _TRUNCATED_RE.match(lines[-1]):
            marker = lines.pop()
    kept = [ln for ln in lines if ln and _keep_result(ln, policy)]
    if marker is not None:
        kept.append(marker)
    return b"".join(ln + b"\n" for ln in kept)


def main(argv):
    inv = None
    try:
        if argv[:1] in (["--help"], ["--self-check"]):
            return guard.skeleton_main(argv, SYNOPSIS)  # neither writes a log row
        inv = guard.Invocation("fs-read", argv, {"find", *_FLAGS})
        deadline = inv.deadline  # counts from the row's ts instant
        policy = guard.load_policy()
        if not argv:
            raise guard.Refused("usage")
        # The option check runs before any usage fault (US-CLIREG-SHELLUTIL-06 AC-02): with
        # no subcommand yet, or an unknown one, there is no allowlist, so a - token is `option`.
        if argv[0].startswith("-"):
            raise _refused_option(argv[0])
        sub, toks = argv[0], list(argv[1:])
        if sub == "find":
            start, expr = _parse_find(toks)
            call = ["find", "-P", guard.check_path(start, policy), *expr]
        elif sub in _FLAGS:
            opts, paths = _parse_simple(sub, toks)
            call = [sub, *opts, *(guard.check_path(p, policy) for p in paths)]
        else:
            for t in toks:
                if t.startswith("-"):
                    raise _refused_option(t)
            raise guard.Refused("usage")
        r = guard.run_capped(call, deadline)
        out = _filter_find(r.stdout, r.truncated, policy) if sub == "find" else r.stdout
        return guard.finish(inv, r, out)  # the log row, then stdout, then stderr
    except guard.Refused as exc:
        return guard.refuse(exc, SYNOPSIS, inv)
    except Exception as exc:  # the one broad handler of the exit contract: a wrapper-side
        # failure must never surface as the tool's own exit 1 (a traceback's exit code)
        return guard.internal(exc, inv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
