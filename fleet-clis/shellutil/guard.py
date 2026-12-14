"""shellutil guard: the shared exit and output contract of the fs-read and git-ro wrappers.

Every subprocess a wrapper starts goes through run_capped(argv, deadline):
- in its own session (its own process group), stdin from /dev/null, no shell;
- one absolute deadline (time.monotonic() based), computed once by the wrapper from
  DEADLINE_S; on expiry the whole process group is killed and the call reads as a
  timeout (code 124, no stdout, stderr "timeout: 10 s");
- stdout streamed and capped at MAX_LINES lines or MAX_BYTES bytes, whichever comes
  first, with one "[truncated: <n> lines / <m> bytes omitted]" marker as the last line;
  only the kept part plus one read buffer is held in memory;
- stderr cut to its first STDERR_BYTES bytes, without a marker;
- stdout plus stderr at most OUTPUT_BOUND bytes: the gateway's terminal tool merges
  stderr into stdout and keeps one head/tail window, which must stay above the bound;
- every stdout line and the captured stderr pass through sanitise() before the caps
  count them, so the caps count what is relayed.

The deadline and the caps are constants: no env var or argument changes them.
POSIX only (process groups); the wrappers drive POSIX tools.
"""
from __future__ import annotations

import datetime
import fnmatch
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import time
from dataclasses import dataclass

DEADLINE_S = 10
MAX_LINES = 2000
MAX_BYTES = 45_000
STDERR_BYTES = 4000
OUTPUT_BOUND = MAX_BYTES + STDERR_BYTES + 100  # 100 bytes bound the marker line
TIMEOUT_CODE = 124
_READ_SIZE = 64 * 1024
_STDERR_RAW = 16 * STDERR_BYTES  # raw stderr kept for sanitising; escapes can shrink it a lot

# --- sanitising (US-CLIREG-SHELLUTIL-05 AC-02) ------------------------------------------------
#
# File content must not spoof the exit code the adapter parses from the tool output, nor
# redraw the agent's terminal. Steps, in order: decode UTF-8 (errors=replace); remove ANSI
# escapes whole (CSI, OSC, two-byte ESC <char>); strip the remaining C0/C1 controls (Unicode
# category Cc) except newline and tab; replace any line ending in EXIT=<n> (then only spaces
# or tabs) with a fixed line. That last step covers both adapter parsers: the whole-line
# `^[ \t]*EXIT=(-?\d+)[ \t]*$` and the final-sentence `\.[ \t]+EXIT=(-?\d+)\s*\Z`.

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]"           # CSI
                      r"|\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)?"  # OSC, BEL or ST terminated
                      r"|\x1b[^\n]")                        # two-byte ESC <char>
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_EXIT_TAIL_RE = re.compile(r"EXIT=-?\d+[ \t]*$")
ELIDED_LINE = "[shellutil: exit-marker line elided]"


def sanitise(data: bytes) -> str:
    text = _CONTROL_RE.sub("", _ANSI_RE.sub("", bytes(data).decode("utf-8", errors="replace")))
    return "\n".join(ELIDED_LINE if _EXIT_TAIL_RE.search(line) else line
                     for line in text.split("\n"))


def _cut_sanitised(clean: bytes, limit: int) -> bytes:
    """Cut sanitised bytes to `limit`. A cut can leave a partial last line that now ends in
    EXIT=<n> (`EXIT=12345` cut to `EXIT=1`); that partial line is dropped. Every complete
    line was already elided, so no other line can end that way."""
    cut = _utf8_cut(clean, limit)
    if len(cut) < len(clean):
        last = cut.rsplit(b"\n", 1)[-1]
        if _EXIT_TAIL_RE.search(last.decode("utf-8")):
            cut = cut[:len(cut) - len(last)]
    return cut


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
    """Keeps whole lines while both caps hold; counts the rest without storing it.

    Each complete line is sanitised before the caps count it, so `kept` holds sanitised
    bytes; the marker's omitted counts are of the child's raw output (`kept_raw`). A line
    with no newline yet is held raw, and overflows once its raw length passes the byte
    budget: that bounds memory, at the cost of judging an unterminated line by its raw size."""

    def __init__(self, raw: bool = False) -> None:
        self.raw = raw               # raw=True: no sanitising (in-process consumers)
        self.kept = bytearray()
        self.kept_raw = 0            # raw bytes of the source lines behind `kept`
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
        clean = bytes(line) if self.raw else sanitise(line).encode("utf-8")
        if self.kept_lines < MAX_LINES and len(self.kept) + len(clean) <= MAX_BYTES:
            self.kept += clean
            self.kept_raw += len(line)
            self.kept_lines += 1
        else:
            self._overflow(line, clean)

    def _overflow(self, line: bytes | bytearray | None = None, clean: bytes | None = None) -> None:
        """The caps are reached. Only a first line that alone exceeds MAX_BYTES is kept
        in part; any later line that does not fit is omitted whole."""
        line = self.pending if line is None else line
        if self.kept_lines == 0 and not self.kept:
            if clean is None:
                clean = bytes(line) if self.raw else sanitise(line).encode("utf-8")
            piece = _cut_sanitised(clean, MAX_BYTES)
            self.kept += piece
            self.kept_raw += len(piece)  # the raw extent of a cut line is not tracked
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
        omitted_bytes = self.total_bytes - self.kept_raw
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


def run_capped(argv: list[str], deadline: float, env: dict | None = None,
               raw: bool = False) -> Result:
    """Run argv under the deadline and caps; see the module docstring.

    `env` is passed to Popen; None keeps the caller's environment (US-CLIREG-SHELLUTIL-02).
    `raw=True` skips sanitising, for output a wrapper consumes in-process and never
    relays, such as git-ro's `--null`-separated config read, whose NUL separators
    sanitise() would strip. Relayed output keeps the default."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True, env=env)
    out, err = _StdoutCap(raw), bytearray()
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
                elif len(err) < _STDERR_RAW:
                    err += chunk[:_STDERR_RAW - len(err)]
        try:
            code = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            return _timeout(proc)
    finally:
        sel.close()
        proc.stdout.close()
        proc.stderr.close()
    stdout = out.finish()
    stderr = (_utf8_cut(err, STDERR_BYTES) if raw
              else _cut_sanitised(sanitise(err).encode("utf-8"), STDERR_BYTES))
    return Result(code, stdout, stderr, truncated=out.truncated)


def _timeout(proc: subprocess.Popen) -> Result:
    _kill_group(proc)
    return _timeout_result()


def _timeout_result() -> Result:
    return Result(TIMEOUT_CODE, b"", f"timeout: {DEADLINE_S} s\n".encode(), timed_out=True)


class DeadlineExceeded(Exception):
    """The call's deadline passed outside the relayed subprocess: in git-ro's in-process
    walk, or in a preflight subprocess whose output is never relayed. The wrapper ends the
    call exactly as on a relayed timeout (timed_out() below), not as a refusal: a refusal
    would blame the repository when only the time ran out."""


# --- test fault hooks (US-CLIREG-SHELLUTIL-06) -------------------------------------------------
#
# The tests run the wrappers as subprocesses, so a monkeypatch cannot reach them; this one env
# var, read here only, is the hook. `raise`: a RuntimeError at the end of the policy load,
# before any subprocess. `walk_sleep`: 1 s between object-store walk entries. Any other value
# is ignored, so a value the gateway agent plants can only slow or refuse its own call, and
# never past the deadline.

FAULT_ENV = "SHELLUTIL_TEST_FAULT"


def _fault() -> str:
    return os.environ.get(FAULT_ENV, "")


def walk_tick(deadline: float) -> None:
    """Called by git-ro's object-store walk between directory entries."""
    if _fault() == "walk_sleep":
        time.sleep(1)
    if time.monotonic() >= deadline:
        raise DeadlineExceeded()


# --- policy: roots, deny list, kill switch (US-CLIREG-SHELLUTIL-05 AC-01) ---------------------
#
# policy.toml sits beside this file (realpath), so a wrapper and its policy always travel
# together; no env var or argument points at another policy. The load fails closed: the
# kill switch is the incident response, so a misspelt or mistyped key refuses every call.

POLICY_PATH = os.path.join(os.path.dirname(os.path.realpath(__file__)), "policy.toml")
_POLICY_KEYS = {"enabled": bool, "roots": list, "deny": list}


class Refused(Exception):
    """A refusal: exit 2, stderr `refused: <reason_class>` (+ `cause: <cause>` for policy).

    `extra` lines follow the first line (`token: <t>` for option, `keys: <k>` for
    repo_config, US-CLIREG-SHELLUTIL-03). `detail` is for the AC-07 invocation-log row
    (US-CLIREG-SHELLUTIL-07) and is never printed here."""

    def __init__(self, reason_class: str, cause: str | None = None,
                 extra: list | None = None, detail: str | None = None) -> None:
        super().__init__(reason_class)
        self.reason_class = reason_class
        self.cause = cause
        self.extra = list(extra) if extra else []
        self.detail = detail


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
    if _fault() == "raise":
        raise RuntimeError(FAULT_ENV)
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


def refuse(exc: Refused, synopsis: str | None = None, inv: Invocation | None = None) -> int:
    """Write the refusal to stderr, exit 2. With `inv`, the AC-07 row goes first."""
    if inv is not None and not _log_or_refuse(inv, "refused", exc.reason_class, 2,
                                              _refusal_detail(exc)):
        return 2
    lines = [f"refused: {exc.reason_class}"]
    if exc.cause:
        lines.append(f"cause: {exc.cause}")
    lines += exc.extra
    if exc.reason_class == "usage" and synopsis:
        lines.append(synopsis)
    sys.stderr.write("\n".join(lines) + "\n")
    return 2


# --- invocation log (US-CLIREG-SHELLUTIL-07) --------------------------------------------------
#
# One JSON line per wrapper call (not --help, not --self-check) in
# <state>/shellutil/invocations.jsonl, appended right before the first byte of output, so
# every output the agent sees has a row behind it. One os.write on an O_APPEND fd, the line
# under LOG_LINE_MAX bytes: both wrappers append to one file and calls can run concurrently,
# and that pair is what keeps rows whole. Keys may be added later, never renamed, retyped or
# removed; readers ignore unknown keys. If the append fails the call is refused `internal`
# with no row and no second append.

LOG_LINE_MAX = 4096
ARGV_TRUNCATED = "[argv truncated]"
DETAIL_MAX = 1024  # bytes of the JSON-encoded detail value
DETAIL_TRUNCATED = " [detail truncated]"


class LogAppendError(Exception):
    """The invocation-log row could not be written (directory or append)."""


def state_dir() -> str:
    """$XDG_STATE_HOME, else ~/.local/state. A relative XDG value is ignored, as the XDG
    spec says, so the log path is always absolute."""
    xdg = os.environ.get("XDG_STATE_HOME", "")
    return xdg if os.path.isabs(xdg) else os.path.join(os.path.expanduser("~"), ".local", "state")


def log_path() -> str:
    return os.path.join(state_dir(), "shellutil", "invocations.jsonl")


def _encode(row: dict) -> bytes:
    # ensure_ascii: argv may carry lone surrogates (undecodable bytes); ASCII output also
    # makes the byte length the string length.
    return (json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")


def _fits(row: dict, argv: list) -> bool:
    return len(_encode(dict(row, argv=argv))) < LOG_LINE_MAX


def _cap_detail(detail: str | None) -> str | None:
    """A detail over DETAIL_MAX bytes (a repo_config key list can be long) is cut to its
    longest prefix that fits with DETAIL_TRUNCATED. With it capped, every field but argv
    is bounded, so cutting argv can always hold LOG_LINE_MAX."""
    if detail is None or len(json.dumps(detail)) <= DETAIL_MAX:
        return detail
    lo, hi = 0, len(detail)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(json.dumps(detail[:mid] + DETAIL_TRUNCATED)) <= DETAIL_MAX:
            lo = mid
        else:
            hi = mid - 1
    return detail[:lo] + DETAIL_TRUNCATED


def encode_row(row: dict) -> bytes:
    """The row as one line under LOG_LINE_MAX bytes. `detail` is capped first; then only
    argv is cut: tokens are dropped from the end, the first token that does not fit is cut
    to what fits, and the literal ARGV_TRUNCATED element ends the list."""
    row = dict(row, detail=_cap_detail(row["detail"]))
    argv = list(row["argv"])
    if _fits(row, argv):
        return _encode(row)
    kept = []
    for tok in argv:
        if _fits(row, kept + [tok, ARGV_TRUNCATED]):
            kept.append(tok)
            continue
        lo, hi = 0, len(tok)  # longest prefix of tok that fits
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _fits(row, kept + [tok[:mid], ARGV_TRUNCATED]):
                lo = mid
            else:
                hi = mid - 1
        if lo:
            kept.append(tok[:lo])
        break
    return _encode(dict(row, argv=kept + [ARGV_TRUNCATED]))


def log_row(row: dict) -> None:
    """Append one row: one os.write on an O_APPEND fd (mode 0600) in a 0700 directory."""
    line = encode_row(row)
    try:
        directory = os.path.dirname(log_path())
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(directory, "invocations.jsonl"),
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            written = os.write(fd, line)
        finally:
            os.close(fd)
    except OSError as exc:
        raise LogAppendError(type(exc).__name__) from exc
    if written != len(line):
        raise LogAppendError("short write")


def _iso_ms(wall: float) -> str:
    """YYYY-MM-DDTHH:MM:SS.mmmZ, UTC."""
    ms = int(wall * 1000)
    stamp = datetime.datetime.fromtimestamp(ms // 1000, tz=datetime.timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms % 1000:03d}Z"


class Invocation:
    """One wrapper call: its start instant (row `ts`) and the deadline counted from the
    same instant, the wrapper name and argv as received. `subcommand` is argv[0] when it
    is one of the wrapper's subcommands, else None."""

    def __init__(self, wrapper: str, argv: list, subcommands) -> None:
        wall, mono = time.time(), time.monotonic()
        self.deadline = mono + DEADLINE_S
        self.ts = _iso_ms(wall)
        self.wrapper = wrapper
        self.argv = list(argv)
        self.subcommand = argv[0] if argv and argv[0] in subcommands else None

    def row(self, outcome: str, reason_class: str | None, exit_code: int,
            detail: str | None) -> dict:
        return {"ts": self.ts, "wrapper": self.wrapper, "subcommand": self.subcommand,
                "argv": self.argv, "outcome": outcome, "reason_class": reason_class,
                "exit": exit_code, "detail": detail}


def _refusal_detail(exc: Refused) -> str | None:
    """policy rows carry the cause; repo_config and the option type preflight set
    `detail` on the Refused; every other refusal has none."""
    if exc.detail is not None:
        return exc.detail
    return exc.cause if exc.reason_class == "policy" else None


def _log_or_refuse(inv: Invocation, outcome: str, reason_class: str | None,
                   exit_code: int, detail: str | None) -> bool:
    """Append the row. On LogAppendError write the internal refusal (no row, no second
    append) and return False: the caller then returns 2 and writes nothing else."""
    try:
        log_row(inv.row(outcome, reason_class, exit_code, detail))
    except LogAppendError:
        sys.stderr.write("refused: internal\nLogAppendError\n")
        return False
    return True


def finish(inv: Invocation, result: Result, stdout: bytes) -> int:
    """Relay a tool run: the row first, then stdout and stderr (stdout is already fully
    buffered by run_capped). A timeout is outcome `timeout`, exit 124."""
    outcome = "timeout" if result.timed_out else "ok"
    if not _log_or_refuse(inv, outcome, None, result.code, None):
        return 2
    sys.stdout.buffer.write(stdout)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(result.stderr)
    return result.code


def timed_out(inv: Invocation) -> int:
    """End a call whose deadline passed outside the relayed subprocess (DeadlineExceeded):
    the same row, stderr line and exit 124 as a relayed timeout."""
    return finish(inv, _timeout_result(), b"")


def internal(exc: Exception, inv: Invocation | None) -> int:
    """The one broad handler of the exit contract: a wrapper-side failure must never
    surface as the tool's own exit 1. Logs an `internal` row (detail = class name),
    except for LogAppendError itself, which already failed to append."""
    name = type(exc).__name__
    if inv is not None and not isinstance(exc, LogAppendError):
        if not _log_or_refuse(inv, "refused", "internal", 2, name):
            return 2
    sys.stderr.write(f"refused: internal\n{name}\n")
    return 2


# --- self-check (US-CLIREG-SHELLUTIL-05 AC-02) -----------------------------------------------
#
# The elision above is coupled to the adapter's two exit-marker expressions. self_check()
# reports when they drift. The env overrides exist for the tests and affect only the calling
# process's self-check; the registration and nightly runs do not carry the agent's env.

ADAPTER_PATTERNS = (r"^[ \t]*EXIT=(-?\d+)[ \t]*$", r"\.[ \t]+EXIT=(-?\d+)\s*\Z")
ADAPTER_PATH = "~/.hermes/hermes-adapter/hermes_adapter/tools/cli_registry.py"
HERMES_CONFIG_PATH = "~/.hermes/config.yaml"
ADAPTER_WARNING = "WARNING adapter exit-marker patterns changed; re-check the shellutil elision"


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


GATEWAY_MAX_BYTES_DEFAULT = 50_000  # the gateway's default when the key is absent or invalid


def tool_output_max_bytes(text: str) -> int:
    """`max_bytes` of the top-level `tool_output:` block, by a line scan (no YAML parser).
    Only the block's direct children count. An absent or non-positive-integer value is the
    gateway's default, as the gateway itself reads it."""
    in_block, child_indent = False, None
    for line in text.splitlines():
        body = line.split("#", 1)[0].rstrip()
        if not body.strip():
            continue
        indent = len(body) - len(body.lstrip())
        if indent == 0:
            in_block, child_indent = body == "tool_output:", None
            continue
        if not in_block:
            continue
        if child_indent is None:
            child_indent = indent
        if indent != child_indent:
            continue
        key, sep, value = body.strip().partition(":")
        if sep and key == "max_bytes":
            try:
                parsed = int(value.strip().strip("'\""))
            except ValueError:
                return GATEWAY_MAX_BYTES_DEFAULT
            return parsed if parsed > 0 else GATEWAY_MAX_BYTES_DEFAULT
    return GATEWAY_MAX_BYTES_DEFAULT


def self_check(extra_check=None) -> int:
    """Print one WARNING line per problem, then `self-check: ok` (exit 0) or
    `self-check: <n> warning(s)` (exit 1). Prints no file content.

    `extra_check` (US-CLIREG-SHELLUTIL-03 AC-02): a callable returning a list of
    WARNING lines, run after the fixed checks; git-ro passes its git-version floor,
    fs-read passes nothing."""
    warnings, disabled = [], False
    try:
        load_policy()
    except Refused as exc:
        if exc.reason_class == "disabled":
            disabled = True
        else:
            warnings.append(f"WARNING policy {exc.cause}")
    adapter = os.path.expanduser(os.environ.get("SHELLUTIL_ADAPTER_CLI_REGISTRY") or ADAPTER_PATH)
    text = _read_text(adapter)
    if text is None:
        warnings.append(f"WARNING cannot read {adapter}")
    elif (not all(p in text for p in ADAPTER_PATTERNS)
          or sum("re.compile(" in ln and "EXIT" in ln for ln in text.splitlines()) != 2):
        warnings.append(ADAPTER_WARNING)
    config = os.path.expanduser(os.environ.get("SHELLUTIL_HERMES_CONFIG") or HERMES_CONFIG_PATH)
    config_text = _read_text(config)
    if config_text is None:
        warnings.append(f"WARNING cannot read {config}")
    else:  # the gateway's terminal tool cuts longer output itself (US-CLIREG-SHELLUTIL-06)
        max_bytes = tool_output_max_bytes(config_text)
        if max_bytes < OUTPUT_BOUND:
            warnings.append(f"WARNING tool_output.max_bytes={max_bytes} is below the "
                            f"shellutil output bound {OUTPUT_BOUND}")
    if extra_check is not None:
        warnings.extend(extra_check())
    for line in warnings:
        print(line)
    if warnings:
        print(f"self-check: {len(warnings)} warning(s)")
        return 1
    print("self-check: ok" + (", disabled" if disabled else ""))
    return 0


def skeleton_main(argv: list, synopsis: str, extra_check=None) -> int:
    """The wrapper skeleton of US-CLIREG-SHELLUTIL-05: --help, --self-check, the policy load
    and the path checks. A call that passes them is refused `usage` until the wrapper stories
    add the subcommands (fs-read: -04, git-ro: -02/-03). `extra_check` goes to self_check()."""
    if argv[:1] == ["--help"]:  # prints both paths without loading the policy (AC-07)
        print(synopsis)
        print(f"policy: {POLICY_PATH}")
        print(f"log: {log_path()}")
        return 0
    if argv[:1] == ["--self-check"]:
        return self_check(extra_check) if len(argv) == 1 else refuse(Refused("usage"), synopsis)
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
