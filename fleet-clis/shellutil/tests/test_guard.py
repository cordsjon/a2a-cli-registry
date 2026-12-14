"""shellutil guard.py: exit and output contract (US-CLIREG-SHELLUTIL-06).

Runs by explicit path, as fleet-clis/md2pdf/tests do; pyproject testpaths do not
collect it. The wrapper-level cases (one call per reason class, the FIFO timeout,
walk_sleep, --self-check) arrive with the wrappers that produce them.
"""
from __future__ import annotations

import os
import sys
import time
import tracemalloc
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import guard  # noqa: E402


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def _deadline(seconds: float = guard.DEADLINE_S) -> float:
    return time.monotonic() + seconds


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _split_marker(stdout: bytes) -> tuple[bytes, bytes]:
    """(body, marker line): the marker is always the last stdout line."""
    body, _, marker = stdout.rstrip(b"\n").rpartition(b"\n")
    return body + b"\n" if body else body, marker


class TestExitContract:
    def test_output_within_caps_passes_through_with_exit_code(self):
        r = guard.run_capped(_py("import sys; print('a'); print('b'); sys.exit(3)"), _deadline())
        assert (r.code, r.stdout, r.truncated) == (3, b"a\nb\n", False)

    def test_byte_cap_cuts_whole_lines_and_keeps_exit_code(self):
        # 60 000 bytes in 600 lines: under the line cap, over the byte cap.
        r = guard.run_capped(
            _py("import sys\nfor _ in range(600): sys.stdout.write('x' * 99 + '\\n')\nsys.exit(1)"),
            _deadline())
        body, marker = _split_marker(r.stdout)
        assert r.code == 1
        assert len(body) <= guard.MAX_BYTES and body.endswith(b"\n")
        kept = body.count(b"\n")
        assert marker == f"[truncated: {600 - kept} lines / {60_000 - len(body)} bytes omitted]".encode()

    def test_line_cap(self):
        r = guard.run_capped(_py("for i in range(2500): print(i)"), _deadline())
        lines = r.stdout.splitlines()
        assert len(lines) == guard.MAX_LINES + 1
        assert lines[-1].startswith(b"[truncated: 500 lines / ")

    def test_single_long_line_cut_on_utf8_boundary(self):
        # One ASCII byte, then 3-byte characters: byte 48 000 falls inside a character.
        r = guard.run_capped(
            _py("import sys; sys.stdout.buffer.write(b'a' + '\\u20ac'.encode() * 33333)"), _deadline())
        body, _, marker = r.stdout.rstrip(b"\n").rpartition(b"\n")
        assert 0 < len(body) <= guard.MAX_BYTES
        body.decode("utf-8")  # raises if the cut split a character
        assert marker == f"[truncated: 1 lines / {100_000 - len(body)} bytes omitted]".encode()

    def test_stderr_cut_to_4000_bytes_without_marker(self):
        r = guard.run_capped(_py("import sys; sys.stderr.write('e' * 9000)"), _deadline())
        assert r.stderr == b"e" * guard.STDERR_BYTES

    def test_child_stdin_is_eof(self):
        r = guard.run_capped(_py("import sys; print(repr(sys.stdin.read()))"), _deadline())
        assert r.stdout == b"''\n"

    def test_300mb_without_newline_stays_under_16mb(self):
        code = "import sys\nb = b'x' * (1 << 20)\nfor _ in range(300): sys.stdout.buffer.write(b)"
        tracemalloc.start()
        try:
            r = guard.run_capped(_py(code), _deadline())
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert r.code == 0 and r.truncated
        assert peak < 16 * (1 << 20)

    @pytest.mark.slow
    def test_timeout_kills_child_and_grandchild(self, tmp_path):
        pids = tmp_path / "pids"
        code = ("import os, subprocess, sys, time\n"
                "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"open({str(pids)!r}, 'w').write(f'{{os.getpid()}} {{g.pid}}')\n"
                "print('partial', flush=True)\n"
                "time.sleep(60)")
        t0 = time.monotonic()
        r = guard.run_capped(_py(code), _deadline())
        assert time.monotonic() - t0 < guard.DEADLINE_S + 2
        assert (r.code, r.stdout, r.stderr) == (124, b"", b"timeout: 10 s\n")
        child, grandchild = map(int, pids.read_text().split())
        time.sleep(0.2)
        assert not _alive(child) and not _alive(grandchild)
