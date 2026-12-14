#!/usr/bin/env python3
"""git-ro: read-only git wrapper for the Hermes gateway agent.

Containment (US-CLIREG-SHELLUTIL-02): --repo must be a repository top level under
a policy root, and every redirect the repository carries — the git dir, its
commondir, each core.worktree value, the alternates chain and the object store —
is checked in-process, by value, before any git subprocess runs. The subcommand
allowlists, config preflight and hardening flags are US-CLIREG-SHELLUTIL-03's;
until they land only `status --short` and `log --oneline -n 1` reach git.

Policy, path checks and the exit contract live in ../shellutil/guard.py. Standard
library only; runs without PYTHONPATH, so it puts its own shellutil dir on sys.path.
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "shellutil"))

import guard  # noqa: E402

SYNOPSIS = "usage: git-ro.py <status|log|diff|show|branch> --repo <path> [options] [revision ...] [-- <path> ...]"
_MAX_ALTERNATES = 5
_ALLOWED_FORMS = {("status", "--short"), ("log", "--oneline", "-n", "1")}


def build_env(resolved_repo: str) -> dict:
    """The subprocess env: the caller's without any `GIT_*` redirect, plus the ceiling
    against upward discovery. US-CLIREG-SHELLUTIL-03's reduced env replaces the base."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(resolved_repo)
    return env


def _parse_argv(argv: list) -> tuple:
    """subcommand, the --repo value (exactly once), and the other tokens in order."""
    if not argv or argv[0].startswith("-"):
        raise guard.Refused("usage")
    sub, rest, repo = argv[0], [], None
    i = 1
    while i < len(argv):
        if argv[i] == "--repo":
            if repo is not None or i + 1 >= len(argv):
                raise guard.Refused("usage")
            repo = argv[i + 1]
            i += 2
        else:
            rest.append(argv[i])
            i += 1
    if repo is None:
        raise guard.Refused("usage")
    return sub, repo, tuple(rest)


def _read_lines(path: str) -> list:
    """Read a redirect file; present but unreadable refuses with containment, not internal."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().splitlines()
    except OSError:
        raise guard.Refused("containment") from None


def _git_dir(resolved: str, policy: guard.Policy) -> tuple:
    """The git dir and its commondir, both contained. Every redirect target goes through
    guard.check_path, so the deny list applies to it exactly as to --repo."""
    dotgit = os.path.join(resolved, ".git")
    if os.path.isdir(dotgit):
        gitdir = os.path.realpath(dotgit)
    elif os.path.isfile(dotgit):
        # A relative gitdir: value resolves against the directory holding the .git file.
        values = [ln[len("gitdir: "):] for ln in _read_lines(dotgit) if ln.startswith("gitdir: ")]
        if len(values) != 1:
            raise guard.Refused("containment")
        gitdir = os.path.realpath(os.path.join(resolved, values[0]))
    else:
        # Not a repository top level: git would walk upward to an enclosing repository.
        raise guard.Refused("containment")
    guard.check_path(gitdir, policy)
    commondir = gitdir
    cd_file = os.path.join(gitdir, "commondir")
    if os.path.exists(cd_file):
        values = _read_lines(cd_file)
        if not values or not values[0]:
            raise guard.Refused("containment")
        commondir = os.path.realpath(os.path.join(gitdir, values[0]))  # relative: against the git dir
        guard.check_path(commondir, policy)
    return gitdir, commondir


def _check_object_stores(commondir: str, policy: guard.Policy) -> None:
    """The repo's own store and the alternates chain, each contained, then a symlink-free
    lstat walk over every store. The chain counts alternate stores only; more than
    _MAX_ALTERNATES, or a line in git's quoted form, fails closed."""
    objects = os.path.join(commondir, "objects")
    if os.path.islink(objects):
        raise guard.Refused("containment")
    own = os.path.realpath(objects)
    guard.check_path(own, policy)
    stores, queue, seen, alternates = [own], [own], {own}, 0
    while queue:
        store = queue.pop(0)
        alt_file = os.path.join(store, "info", "alternates")
        if not os.path.exists(alt_file):
            continue
        for line in _read_lines(alt_file):
            if not line or line.startswith("#"):
                continue
            if line.startswith('"'):
                raise guard.Refused("containment")
            alt = os.path.realpath(os.path.join(store, line))  # relative: against that store
            guard.check_path(alt, policy)
            if alt in seen:
                continue
            alternates += 1
            if alternates > _MAX_ALTERNATES:
                raise guard.Refused("containment")
            seen.add(alt)
            stores.append(alt)
            queue.append(alt)
    for store in stores:
        for dirpath, dirnames, filenames in os.walk(store):
            for name in dirnames + filenames:
                if os.path.islink(os.path.join(dirpath, name)):
                    raise guard.Refused("containment")


def _check_worktree_values(resolved: str, gitdir: str, policy: guard.Policy,
                           deadline: float, env: dict) -> None:
    """The config read, and containment of every core.worktree value in any scope other
    than command. raw=True keeps the NUL separators that sanitise() would strip; the
    output is consumed here and never relayed. A failed or truncated read means the
    values cannot be verified, so it fails closed."""
    r = guard.run_capped(["git", "-C", resolved, "config", "--includes",
                          "--show-scope", "--null", "--list"], deadline, env=env, raw=True)
    if r.code != 0 or r.truncated:
        raise guard.Refused("containment")
    tokens = r.stdout.split(b"\0")  # records: <scope> NUL <key> LF <value> NUL
    for scope, record in zip(tokens[0::2], tokens[1::2]):
        key, _, value = record.partition(b"\n")
        if key == b"core.worktree" and scope != b"command":
            # A relative value resolves against the git directory, as git does.
            target = os.path.realpath(os.path.join(gitdir, value.decode("utf-8", "replace")))
            guard.check_path(target, policy)


def main(argv):
    try:
        if argv[:1] in (["--help"], ["--self-check"]):
            return guard.skeleton_main(argv, SYNOPSIS)
        deadline = time.monotonic() + guard.DEADLINE_S  # one deadline over both subprocesses
        policy = guard.load_policy()
        sub, repo, rest = _parse_argv(argv)
        resolved = guard.check_path(repo, policy)
        gitdir, commondir = _git_dir(resolved, policy)
        _check_object_stores(commondir, policy)
        env = build_env(resolved)
        _check_worktree_values(resolved, gitdir, policy, deadline, env)
        if (sub, *rest) not in _ALLOWED_FORMS:
            raise guard.Refused("usage")
        r = guard.run_capped(["git", "-C", resolved, sub, *rest], deadline, env=env)
        sys.stdout.buffer.write(r.stdout)
        sys.stderr.buffer.write(r.stderr)
        return r.code
    except guard.Refused as exc:
        return guard.refuse(exc, SYNOPSIS)
    except Exception as exc:  # the one broad handler of the exit contract: a wrapper-side
        # failure must never surface as the tool's own exit 1 (a traceback's exit code)
        sys.stderr.write(f"refused: internal\n{type(exc).__name__}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
