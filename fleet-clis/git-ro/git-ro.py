#!/usr/bin/env python3
"""git-ro: read-only git wrapper for the Hermes gateway agent.

Containment (US-CLIREG-SHELLUTIL-02): --repo must be a repository top level under
a policy root, and every redirect the repository carries — the git dir, its
commondir, each core.worktree value, the alternates chain and the object store —
is checked by value before any git subprocess runs; the config read that carries
the core.worktree values is the first subprocess.

Surface (US-CLIREG-SHELLUTIL-03): per-subcommand option allowlists, the revision
type preflight (only commits and trees are readable), exclude pathspecs for the
policy's denied files, the repo-config preflight with its refused-key list, fixed
hardening flags and a reduced env on every git subprocess, and the git version
floor in --self-check.

Policy, path checks and the exit contract live in ../shellutil/guard.py. Standard
library only; runs without PYTHONPATH, so it puts its own shellutil dir on sys.path.
"""
from __future__ import annotations  # --help runs on the system 3.9 (see test_guard)

import os
import re
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "shellutil"))

import guard  # noqa: E402

SYNOPSIS = "usage: git-ro.py <status|log|diff|show|branch> --repo <path> [options] [revision ...] [-- <path> ...]"
_MAX_ALTERNATES = 5
_TOKEN_BYTES = 200
_KEYS_LINE_BYTES = 1024
_KEYS_TRUNCATED = " [keys truncated]"

# --- allowlists (AC-01) ------------------------------------------------------------------

_PRETTY = ("oneline", "short", "medium", "full")
_DECIMAL_RE = re.compile(r"[0-9]+\Z")


def _int_in(value: str, lo: int, hi: int) -> bool:
    return bool(_DECIMAL_RE.match(value)) and lo <= int(value) <= hi


def _any_text(value: str) -> bool:
    return True


_FLAGS = {
    "status": {"-s", "--short", "-b", "--branch", "--porcelain"},
    "log": {"--oneline", "--stat", "-p", "--patch"},
    "diff": {"--stat", "--name-only", "--name-status", "--cached", "--staged"},
    "show": {"--stat", "--name-only"},
    "branch": {"-a", "-r", "-v", "--list"},
}
_ATTACHED = {  # --opt=<value> spellings, one validator per option
    "status": {"--untracked-files": lambda v: v in ("no", "normal")},
    "log": {"--max-count": lambda v: _int_in(v, 1, 500),
            "--pretty": lambda v: v in _PRETTY,
            "--since": _any_text, "--until": _any_text,
            "--author": _any_text, "--grep": _any_text},
    "diff": {},
    "show": {"--pretty": lambda v: v in _PRETTY},
    "branch": {},
}
_TWO_TOKEN = {  # `-opt N` spellings: two argv tokens, N a bounded decimal
    "log": {"-n": (1, 500)},
    "diff": {"-U": (0, 20)},
    "status": {}, "show": {}, "branch": {},
}
_REVISIONS = {"log", "diff", "show"}  # subcommands with revision positionals
_PATHSPEC = {"log", "diff", "show"}   # calls that end with -- and the excludes

# --- fixed hardening (AC-02) --------------------------------------------------------------

_HARDEN_GLOBAL = ["--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=",
                  "-c", "core.hooksPath=/dev/null", "-c", "core.pager=cat",
                  "-c", "log.showSignature=false"]
_HARDEN_SUB = {
    "status": ["--ignore-submodules=all"],
    "log": ["--no-ext-diff", "--no-textconv", "--ignore-submodules=all"],
    "diff": ["--no-ext-diff", "--no-textconv", "--ignore-submodules=all"],
    "show": ["--no-ext-diff", "--no-textconv", "--ignore-submodules=all"],
    "branch": [],
}
_REFUSED_KEY_RES = [re.compile(p + r"\Z", re.IGNORECASE) for p in (
    r"core\.fsmonitor", r"core\.pager", r"core\.sshcommand", r"core\.editor",
    r"pager\..*", r"diff\.external", r"diff\..*\.command", r"diff\..*\.textconv",
    r"filter\..*", r"gpg\..*", r"log\.showsignature", r"include\.path",
    r"includeif\..*", r"extensions\.partialclone", r"remote\..*\.promisor")]
_GIT_VERSION_FLOOR = (2, 53, 0)


def build_env(resolved_repo: str | None) -> dict:
    """The reduced subprocess env (AC-02): PATH, HOME and LANG from the caller, the fixed
    GIT_* guards, and — when a repo is resolved — the ceiling against upward discovery."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    if resolved_repo is not None:
        env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(resolved_repo)
    return env


def _git_version_check() -> list:
    """AC-02 version floor: the refused-key list and the hardening flags are measured on
    git 2.53/2.54 only, so an older (or unreadable) git gets one WARNING line."""
    try:
        r = guard.run_capped(["git", "--version"], time.monotonic() + guard.DEADLINE_S,
                             env=build_env(None))
    except OSError:
        r = None
    m = (re.search(r"(\d+)\.(\d+)\.(\d+)", r.stdout.decode("utf-8", "replace"))
         if r is not None and r.code == 0 else None)
    if m is None:
        return ["WARNING git unknown is older than the tested 2.53"]
    if tuple(int(x) for x in m.groups()) < _GIT_VERSION_FLOOR:
        return [f"WARNING git {m.group(0)} is older than the tested 2.53"]
    return []


def _refused_option(token: str, detail: str | None = None) -> guard.Refused:
    """An `option` refusal names its first refused argv token on a second stderr line,
    sanitised as AC-12 fixes and cut to 200 bytes at a UTF-8 character boundary."""
    clean = guard.sanitise(token.encode("utf-8", "replace"))
    cut = guard._utf8_cut(clean.encode("utf-8"), _TOKEN_BYTES).decode("utf-8")
    return guard.Refused("option", extra=[f"token: {cut}"], detail=detail)


def _parse_argv(argv: list) -> tuple:
    """subcommand, the --repo value, the other tokens in order, and whether --repo came
    exactly once with a value. That shape fault is `usage`, raised by main only after the
    option check has walked the whole argv (US-CLIREG-SHELLUTIL-06 AC-02)."""
    if not argv:
        raise guard.Refused("usage")
    if argv[0].startswith("-"):  # before the subcommand no allowlist applies (-C <dir> ...)
        raise _refused_option(argv[0])
    sub, rest, repo, repo_ok = argv[0], [], None, True
    i = 1
    while i < len(argv):
        if argv[i] == "--repo":
            if repo is not None or i + 1 >= len(argv):
                repo_ok = False
            else:
                repo = argv[i + 1]
            i += 2
        else:
            rest.append(argv[i])
            i += 1
    return sub, repo, tuple(rest), repo_ok and repo is not None


def _parse_surface(sub: str, rest: tuple) -> tuple:
    """The AC-01 allowlist walk: options, revisions and the -- paths, all judged in-process
    before any subprocess. Any `-` token outside the subcommand's allowlist refuses
    `option`. The fourth value is False when a positional stands where the subcommand
    takes none, a `usage` fault main raises after the walk."""
    if sub not in _FLAGS:  # unknown subcommand: no allowlist, so any - token is `option`
        for t in rest:
            if t.startswith("-"):
                raise _refused_option(t)
        raise guard.Refused("usage")
    opts, revisions, paths, positional_ok = [], [], [], True
    toks, seen_dd, i = list(rest), False, 0
    while i < len(toks):
        t = toks[i]
        if not seen_dd and t == "--":
            seen_dd = True
            i += 1
            continue
        if seen_dd:
            if sub == "branch" or t.startswith(":") or any(c in t for c in "*?["):
                raise _refused_option(t)  # branch lists only; paths are literal
            paths.append(t)
            i += 1
            continue
        if t.startswith("-"):
            if t in _FLAGS[sub]:
                opts.append(t)
                i += 1
                continue
            limits = _TWO_TOKEN[sub].get(t)
            if limits is not None:
                if i + 1 < len(toks) and _int_in(toks[i + 1], *limits):
                    # git itself takes -U only attached (-U3); separated, diff reads the
                    # value as a revision. The attached form is equivalent for -n too.
                    opts.append(t + toks[i + 1])
                    i += 2
                    continue
                raise _refused_option(t if i + 1 >= len(toks) else f"{t} {toks[i + 1]}")
            name, eq, value = t.partition("=")
            check = _ATTACHED[sub].get(name)
            if eq and check is not None and check(value):
                opts.append(t)
                i += 1
                continue
            raise _refused_option(t)
        if sub not in _REVISIONS:  # status and branch take no revision
            positional_ok = False
            i += 1
            continue
        if ":" in t:  # a revision may not start with - or contain :
            raise _refused_option(t)
        revisions.append(t)
        i += 1
    return opts, revisions, paths, positional_ok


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


def _check_object_stores(commondir: str, policy: guard.Policy, deadline: float) -> None:
    """The repo's own store and the alternates chain, each contained, then a symlink-free
    lstat walk over every store. The chain counts alternate stores only; more than
    _MAX_ALTERNATES, or a line in git's quoted form, fails closed. The walk checks the
    call's deadline between entries (guard.walk_tick), so a pathological store ends the
    call as a timeout."""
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
                guard.walk_tick(deadline)
                if os.path.islink(os.path.join(dirpath, name)):
                    raise guard.Refused("containment")


def _config_preflight(git: list, gitdir: str, policy: guard.Policy,
                      deadline: float, env: dict) -> None:
    """The first subprocess of every call (AC-02): one config read that carries both the
    -02 core.worktree containment and the refused-key scan. raw=True keeps the NUL
    separators that sanitise() would strip; values are read only for the worktree
    containment and are never printed or logged. A non-zero read means the wrapper
    cannot vouch for the repo's config; a truncated one hides later values. Both fail
    closed."""
    r = guard.run_capped([*git, "config", "--includes", "--show-scope", "--null", "--list"],
                         deadline, env=env, raw=True)
    if r.timed_out:  # out of time, not an unreadable config (US-CLIREG-SHELLUTIL-06, Q3360)
        raise guard.DeadlineExceeded()
    if r.code != 0:
        extra = ["keys: <unreadable>"]
        err = guard.sanitise(r.stderr).strip()
        if err:
            extra += err.split("\n")
        raise guard.Refused("repo_config", extra=extra, detail="unreadable")
    if r.truncated:
        raise guard.Refused("containment")
    records = []  # (scope, key bytes, value bytes); record: <scope> NUL <key> LF <value> NUL
    tokens = r.stdout.split(b"\0")
    for scope, record in zip(tokens[0::2], tokens[1::2]):
        key, _, value = record.partition(b"\n")
        if scope != b"command":  # the command scope is the wrapper's own -c flags
            records.append((key, value))
    for key, value in records:  # -02's containment first: it is the stronger refusal
        if key == b"core.worktree":
            # A relative value resolves against the git directory, as git does.
            target = os.path.realpath(os.path.join(gitdir, value.decode("utf-8", "replace")))
            guard.check_path(target, policy)
    matched = []
    for key, _ in records:
        kstr = key.decode("utf-8", "replace")
        if kstr not in matched and any(rx.match(kstr) for rx in _REFUSED_KEY_RES):
            matched.append(kstr)
    if matched:
        names = ", ".join(matched)
        raise guard.Refused("repo_config", extra=[_keys_line(names)], detail=names)


def _keys_line(names: str) -> str:
    """The `keys:` stderr line. Key names come from the repository's own config (a
    subsection may hold any byte but NUL and newline), so the line is sanitised, and cut to
    _KEYS_LINE_BYTES at a UTF-8 character boundary with a suffix when longer: the bound the
    log row puts on `detail` (US-CLIREG-SHELLUTIL-06 AC-03)."""
    clean = guard.sanitise(f"keys: {names}".encode("utf-8", "replace")).encode("utf-8")
    if len(clean) <= _KEYS_LINE_BYTES:
        return clean.decode("utf-8")
    return guard._cut_sanitised(clean, _KEYS_LINE_BYTES).decode("utf-8") + _KEYS_TRUNCATED


def _endpoints(revision: str) -> list:
    """The non-empty endpoints of an A..B or A...B range; a plain revision is its own."""
    if "..." in revision:
        parts = revision.split("...", 1)
    elif ".." in revision:
        parts = revision.split("..", 1)
    else:
        return [revision]
    return [p for p in parts if p]


def _type_preflight(git: list, revisions: list, deadline: float, env: dict) -> None:
    """AC-01 revision type preflight (Q995): only commits and trees are readable; a tag is
    judged by what it points to. Anything else — above all a blob, which `show` would
    print even past the exclude pathspecs — refuses `option` before the call runs."""
    for revision in revisions:
        for endpoint in _endpoints(revision):
            typ = _cat_file_type(git, endpoint, deadline, env)
            if typ == "tag":
                typ = _cat_file_type(git, endpoint + "^{}", deadline, env)
            if typ not in ("commit", "tree"):
                raise _refused_option(revision, detail=f"type:{typ}")


def _cat_file_type(git: list, revision: str, deadline: float, env: dict) -> str:
    r = guard.run_capped([*git, "cat-file", "-t", revision], deadline, env=env)
    if r.timed_out:  # out of time, not an unreadable revision (Q3360)
        raise guard.DeadlineExceeded()
    if r.code != 0:
        return "unreadable"
    return r.stdout.decode("utf-8", "replace").strip()


def _exclude_pathspecs(policy: guard.Policy, toplevel: str) -> list:
    """AC-01 denied history: one exclude per deny pattern, so no denied file's content or
    diff is printed even when it is committed. A prefix deny that covers the whole
    repository refuses the call instead."""
    specs = []
    for pattern in policy.deny:
        if pattern.startswith("**/"):
            specs.append(f":(exclude,glob)**/{pattern[3:]}")
        elif pattern.endswith("/**"):
            prefix = os.path.realpath(os.path.expanduser(pattern[:-3]))
            if guard.is_under(toplevel, prefix):
                raise guard.Refused("deny")
            if guard.is_under(prefix, toplevel):
                specs.append(f":(exclude,literal){os.path.relpath(prefix, toplevel)}")
    return specs


def main(argv):
    inv = None
    try:
        if argv[:1] in (["--help"], ["--self-check"]):  # neither writes a log row
            return guard.skeleton_main(argv, SYNOPSIS, extra_check=_git_version_check)
        inv = guard.Invocation("git-ro", argv, _FLAGS)
        deadline = inv.deadline  # one deadline over every subprocess, from the row's ts
        policy = guard.load_policy()
        sub, repo, rest, repo_ok = _parse_argv(argv)
        opts, revisions, paths, positional_ok = _parse_surface(sub, rest)  # option first
        if not (repo_ok and positional_ok):
            raise guard.Refused("usage")
        resolved = guard.check_path(repo, policy)
        gitdir, commondir = _git_dir(resolved, policy)
        _check_object_stores(commondir, policy, deadline)
        for p in paths:
            guard.check_path(p, policy)
        env = build_env(resolved)
        git = ["git", *_HARDEN_GLOBAL, "-C", resolved]
        _config_preflight(git, gitdir, policy, deadline, env)
        _type_preflight(git, revisions, deadline, env)
        call = [*git, sub, *_HARDEN_SUB[sub], *opts, *revisions]
        if sub in _PATHSPEC:
            call += ["--", *(paths or ["."]), *_exclude_pathspecs(policy, resolved)]
        elif paths:
            call += ["--", *paths]
        r = guard.run_capped(call, deadline, env=env)
        return guard.finish(inv, r, r.stdout)  # the log row, then stdout, then stderr
    except guard.Refused as exc:
        return guard.refuse(exc, SYNOPSIS, inv)
    except guard.DeadlineExceeded:  # the walk or a preflight ran out of time: exit 124
        return guard.timed_out(inv)
    except Exception as exc:  # the one broad handler of the exit contract: a wrapper-side
        # failure must never surface as the tool's own exit 1 (a traceback's exit code)
        return guard.internal(exc, inv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
