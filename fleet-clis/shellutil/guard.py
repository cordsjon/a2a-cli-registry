"""shellutil guard: the shared exit and output contract of the fs-read and git-ro wrappers.

Every subprocess a wrapper starts goes through run_capped(argv, deadline):
- in its own session (its own process group), stdin from /dev/null, no shell;
- one absolute deadline (time.monotonic() based), computed once by the wrapper from
  DEADLINE_S; on expiry the whole process group is killed and the call reads as a
  timeout (code 124, no stdout, stderr "timeout: 10 s");
- stdout streamed and capped at MAX_LINES lines or MAX_BYTES bytes, whichever comes
  first, with one "[truncated: <n> lines / <m> bytes omitted]" marker as the last line;
  only the kept part plus one read buffer is held in memory;
- stderr cut to its first STDERR_BYTES bytes, without a marker.

The deadline and the caps are constants: no env var or argument changes them.
POSIX only (process groups); the wrappers drive POSIX tools.
"""
from __future__ import annotations

import fnmatch
import os
import selectors
import signal
import subprocess
import sys
import time
from dataclasses import dataclass

DEADLINE_S = 10
MAX_LINES = 2000
MAX_BYTES = 48_000
STDERR_BYTES = 4000
TIMEOUT_CODE = 124
_READ_SIZE = 64 * 1024


@dataclass
class Result:
    code: int
    stdout: bytes
    stderr: bytes
    truncated: bool = False
    timed_out: bool = False


def _utf8_cut(data: bytes | bytearray, limit: int) -> bytes:
    """The first `limit` bytes of data, cut back so no UTF-8 character is split."""
    if len(data) <= limit:
        return bytes(data)
    cut = limit
    while cut > 0 and (data[cut] & 0xC0) == 0x80:  # data[cut] continues a character
        cut -= 1
    return bytes(data[:cut])


class _StdoutCap:
    """Keeps whole lines while both caps hold; counts the rest without storing it."""

    def __init__(self) -> None:
        self.kept = bytearray()
        self.kept_lines = 0          # lines emitted in full
        self.pending = bytearray()   # the current line, not yet newline-terminated
        self.truncated = False
        self.total_bytes = 0
        self.total_newlines = 0
        self.last_byte = b""

    def feed(self, chunk: bytes) -> None:
        self.total_bytes += len(chunk)
        self.total_newlines += chunk.count(b"\n")
        self.last_byte = chunk[-1:]
        if self.truncated:
            return
        self.pending += chunk
        while not self.truncated:
            nl = self.pending.find(b"\n")
            if nl < 0:
                break
            self._keep(self.pending[:nl + 1])
            del self.pending[:nl + 1]
        if self.truncated:
            self.pending.clear()
        elif len(self.kept) + len(self.pending) > MAX_BYTES:
            self._overflow()

    def _keep(self, line: bytes | bytearray) -> None:
        if self.kept_lines < MAX_LINES and len(self.kept) + len(line) <= MAX_BYTES:
            self.kept += line
            self.kept_lines += 1
        else:
            self._overflow(line)

    def _overflow(self, line: bytes | bytearray | None = None) -> None:
        """The caps are reached. Only a first line that alone exceeds MAX_BYTES is kept
        in part; any later line that does not fit is omitted whole."""
        line = self.pending if line is None else line
        if not self.kept and self.kept_lines == 0 and len(line) > MAX_BYTES:
            self.kept += _utf8_cut(line, MAX_BYTES)
        self.truncated = True
        self.pending.clear()

    def finish(self) -> bytes:
        if not self.truncated and self.pending:
            self._keep(self.pending)
            self.pending.clear()
        if not self.truncated:
            return bytes(self.kept)
        total_lines = self.total_newlines + (1 if self.last_byte not in (b"", b"\n") else 0)
        omitted_lines = total_lines - self.kept_lines
        omitted_bytes = self.total_bytes - len(self.kept)
        body = bytes(self.kept)
        if body and not body.endswith(b"\n"):
            body += b"\n"
        return body + f"[truncated: {omitted_lines} lines / {omitted_bytes} bytes omitted]\n".encode()


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # start_new_session: pgid == pid
    except ProcessLookupError:
        pass
    proc.wait()


def run_capped(argv: list[str], deadline: float) -> Result:
    """Run argv under the deadline and caps; see the module docstring."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)
    out, err = _StdoutCap(), bytearray()
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, "out")
    sel.register(proc.stderr, selectors.EVENT_READ, "err")
    try:
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _timeout(proc)
            for key, _ in sel.select(timeout=remaining):
                chunk = os.read(key.fd, _READ_SIZE)
                if not chunk:
                    sel.unregister(key.fileobj)
                elif key.data == "out":
                    out.feed(chunk)
                elif len(err) < STDERR_BYTES:
                    err += chunk[:STDERR_BYTES - len(err)]
        try:
            code = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            return _timeout(proc)
    finally:
        sel.close()
        proc.stdout.close()
        proc.stderr.close()
    stdout = out.finish()
    return Result(code, stdout, _utf8_cut(err, STDERR_BYTES), truncated=out.truncated)


def _timeout(proc: subprocess.Popen) -> Result:
    _kill_group(proc)
    return Result(TIMEOUT_CODE, b"", f"timeout: {DEADLINE_S} s\n".encode(), timed_out=True)


# --- policy: roots, deny list, kill switch (US-CLIREG-SHELLUTIL-05 AC-01) ---------------------
#
# policy.toml sits beside this file (realpath), so a wrapper and its policy always travel
# together; no env var or argument points at another policy. The load fails closed: the
# kill switch is the incident response, so a misspelt or mistyped key refuses every call.

POLICY_PATH = os.path.join(os.path.dirname(os.path.realpath(__file__)), "policy.toml")
_POLICY_KEYS = {"enabled": bool, "roots": list, "deny": list}


class Refused(Exception):
    """A refusal: exit 2, stderr `refused: <reason_class>` (+ `cause: <cause>` for policy)."""

    def __init__(self, reason_class: str, cause: str | None = None) -> None:
        super().__init__(reason_class)
        self.reason_class = reason_class
        self.cause = cause


@dataclass
class Policy:
    roots: list   # realpath-resolved existing roots
    deny: list    # patterns as written


def load_policy(path: str = POLICY_PATH) -> Policy:
    """Load in the fixed order; the first failure decides the refusal."""
    try:
        import tomllib  # imported here: --help must run on interpreters without it
    except ImportError:
        raise Refused("policy", "no_tomllib") from None
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        raise Refused("policy", "missing") from None
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        raise Refused("policy", "parse") from None
    if (set(data) != set(_POLICY_KEYS)
            or any(type(data[k]) is not t for k, t in _POLICY_KEYS.items())
            or not data["roots"]
            or not all(isinstance(x, str) for x in data["roots"] + data["deny"])):
        raise Refused("policy", "schema")
    if data["enabled"] is False:
        raise Refused("disabled")
    roots = [os.path.realpath(os.path.expanduser(r)) for r in data["roots"]]
    roots = [r for r in roots if os.path.isdir(r)]
    if not roots:
        raise Refused("policy", "no_root")
    return Policy(roots=roots, deny=list(data["deny"]))


def is_under(path: str, root: str) -> bool:
    """Equal to root, or below it: a plain prefix test would admit siblings (root-x)."""
    return path == root or path.startswith(root.rstrip("/") + "/")


def is_denied(resolved: str, deny: list) -> bool:
    for pattern in deny:
        if pattern.endswith("/**") and not pattern.startswith("**/"):
            if is_under(resolved, os.path.realpath(os.path.expanduser(pattern[:-3]))):
                return True
        elif pattern.startswith("**/"):
            if fnmatch.fnmatchcase(os.path.basename(resolved), pattern[3:]):
                return True
    return False


def check_path(token: str, policy: Policy) -> str:
    """Resolve a path operand; deny first (it also covers prefixes outside the roots and
    runs before any existence check), then containment. Returns the resolved path."""
    resolved = os.path.realpath(os.path.expanduser(token))
    if is_denied(resolved, policy.deny):
        raise Refused("deny")
    if not any(is_under(resolved, r) for r in policy.roots):
        raise Refused("containment")
    return resolved


def refuse(exc: Refused, synopsis: str | None = None) -> int:
    lines = [f"refused: {exc.reason_class}"]
    if exc.cause:
        lines.append(f"cause: {exc.cause}")
    if exc.reason_class == "usage" and synopsis:
        lines.append(synopsis)
    sys.stderr.write("\n".join(lines) + "\n")
    return 2


def skeleton_main(argv: list, synopsis: str) -> int:
    """The wrapper skeleton of US-CLIREG-SHELLUTIL-05: --help, the policy load and the path
    checks. A call that passes them is refused `usage` until the wrapper stories add the
    subcommands (fs-read: -04, git-ro: -02/-03)."""
    if argv[:1] == ["--help"]:
        print(synopsis)
        return 0
    try:
        policy = load_policy()
        if not argv or argv[0].startswith("-"):
            raise Refused("usage")
        for token in argv[1:]:
            if not token.startswith("-"):
                check_path(token, policy)
        raise Refused("usage")
    except Refused as exc:
        return refuse(exc, synopsis)
