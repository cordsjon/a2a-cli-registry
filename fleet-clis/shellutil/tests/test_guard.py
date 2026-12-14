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


# --- policy (US-CLIREG-SHELLUTIL-05 AC-01) ----------------------------------------------------

import shutil  # noqa: E402
import subprocess  # noqa: E402

FLEET = Path(__file__).resolve().parents[2]
SYS_PY = "/usr/bin/python3"


@pytest.fixture
def harness(tmp_path, monkeypatch):
    """Copies of shellutil and both wrappers under tmp_path, a fixture root, and a writer
    for the policy.toml beside the copied guard.py (no override exists for its path)."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for d in ("shellutil", "fs-read", "git-ro"):
        shutil.copytree(FLEET / d, tmp_path / d, ignore=shutil.ignore_patterns("tests", "__pycache__", "policy.toml"))
    root = tmp_path / "root"
    root.mkdir()

    def write_policy(text=None, *, roots=None, enabled="true"):
        roots = [str(root)] if roots is None else roots
        if text is None:
            text = f'enabled = {enabled}\nroots = {roots!r}\ndeny = ["**/.env", "**/.env.*", "**/*.env"]\n'.replace("'", '"')
        (tmp_path / "shellutil" / "policy.toml").write_text(text)

    def run(*args, wrapper="fs-read", python=sys.executable, env=None, cwd=None):
        script = tmp_path / wrapper / f"{wrapper}.py"
        return subprocess.run([python, str(script), *args], capture_output=True, text=True,
                              env=env, cwd=cwd, timeout=30)

    return root, write_policy, run


def _refused(r, reason, cause=None):
    lines = r.stderr.splitlines()
    assert r.returncode == 2, r.stderr
    assert lines[0] == f"refused: {reason}"
    if cause:
        assert lines[1] == f"cause: {cause}"


class TestPolicy:
    @pytest.mark.parametrize("wrapper", ["fs-read", "git-ro"])
    def test_help_under_bare_env_from_root_dir(self, harness, wrapper):
        _, _, run = harness
        r = run("--help", wrapper=wrapper, python=SYS_PY, env={"PATH": "/usr/bin:/bin"}, cwd="/")
        assert r.returncode == 0 and r.stdout.startswith(f"usage: {wrapper}.py ")

    def test_help_needs_no_policy(self, harness):
        _, _, run = harness
        assert run("--help").returncode == 0

    @pytest.mark.parametrize("rel", [".env", "a/b/.env", "x.env"])
    def test_env_files_denied_even_when_absent(self, harness, rel):
        root, write_policy, run = harness
        write_policy()
        _refused(run("ls", str(root / rel)), "deny")

    def test_path_outside_root_is_containment(self, harness, tmp_path):
        root, write_policy, run = harness
        write_policy()
        sibling = tmp_path / "root-x"
        sibling.mkdir()
        _refused(run("ls", str(sibling)), "containment")

    def test_missing_policy(self, harness):
        root, _, run = harness
        _refused(run("ls", str(root)), "policy", "missing")

    def test_unparsable_policy(self, harness):
        root, write_policy, run = harness
        write_policy("enabled = = true\n")
        _refused(run("ls", str(root)), "policy", "parse")

    def test_no_existing_root(self, harness, tmp_path):
        root, write_policy, run = harness
        write_policy(roots=[str(tmp_path / "gone")])
        _refused(run("ls", str(root)), "policy", "no_root")

    @pytest.mark.parametrize("text", [
        'enabled = "false"\nroots = ["{root}"]\ndeny = []\n',
        'enable = false\nroots = ["{root}"]\ndeny = []\n',
        'enabled = true\nroots = "{root}"\ndeny = []\n',
    ])
    def test_schema_faults_fail_closed(self, harness, text):
        root, write_policy, run = harness
        write_policy(text.format(root=root))
        _refused(run("ls", str(root)), "policy", "schema")

    def test_kill_switch(self, harness):
        root, write_policy, run = harness
        write_policy(enabled="false")
        _refused(run("ls", str(root)), "disabled")

    def test_no_tomllib_refuses_without_traceback(self, harness):
        root, write_policy, run = harness
        has = subprocess.run([SYS_PY, "-c", "import tomllib"], capture_output=True).returncode == 0
        if has:
            pytest.skip("this interpreter has tomllib")
        write_policy()
        r = run("ls", str(root), python=SYS_PY, env={"PATH": "/usr/bin:/bin"})
        _refused(r, "policy", "no_tomllib")
        assert "Traceback" not in r.stderr
