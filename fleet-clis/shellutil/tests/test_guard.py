"""shellutil guard.py: exit and output contract (US-CLIREG-SHELLUTIL-06), policy
(US-CLIREG-SHELLUTIL-05 AC-01), sanitising and self-check (US-CLIREG-SHELLUTIL-05 AC-02).

Runs by explicit path, as fleet-clis/md2pdf/tests do; pyproject testpaths do not
collect it. TestExitContract test names carry their -06 AC's prefix, so each AC's
verify selects its own: test_deadline_ (AC-01), test_exit_ (AC-02), test_cap_
(AC-03), test_iso_ (AC-04).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import tracemalloc
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import guard  # noqa: E402

FLEET = Path(__file__).resolve().parents[2]
SYS_PY = "/usr/bin/python3"
GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
FS_READ_SYNOPSIS = "usage: fs-read.py <ls|find|head|tail|wc> [options] <path> ..."
TIMEOUT_LINE = f"timeout: {guard.DEADLINE_S} s\n"


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    """No test writes the live invocation log: the state dir is tmp_path's, checked
    before the test runs."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert Path(guard.log_path()).is_relative_to(tmp_path)


def _rows(tmp_path: Path) -> list[dict]:
    log = tmp_path / "state" / "shellutil" / "invocations.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()]


def _git(*args, cwd=None):
    r = subprocess.run(["git", *GIT_ID, *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", str(path))
    (path / "f.txt").write_text("f\n")
    _git("add", "f.txt", cwd=path)
    _git("commit", "-qm", "c", "--", "f.txt", cwd=path)
    return path


def _git_on_path(tmp_path: Path, body: str) -> dict:
    """An env whose PATH starts with a stand-in `git` (a /bin/sh script)."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    shim = bindir / "git"
    shim.write_text("#!/bin/sh\n" + body + "\n")
    shim.chmod(0o755)
    return dict(os.environ, PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}")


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
    # --- AC-01: the deadline ------------------------------------------------------------
    @pytest.mark.slow
    def test_deadline_fifo_head_times_out_with_row(self, harness, tmp_path):
        root, write_policy, run = harness
        write_policy()
        fifo = root / "p"
        os.mkfifo(fifo)  # no writer: head blocks in open()
        r = run("head", "-n", "1", str(fifo))
        assert (r.returncode, r.stdout, r.stderr) == (124, "", TIMEOUT_LINE)
        row = _rows(tmp_path)[-1]
        assert (row["outcome"], row["exit"], row["reason_class"]) == ("timeout", 124, None)

    @pytest.mark.slow
    def test_deadline_timeout_kills_child_and_grandchild(self, tmp_path):
        pids = tmp_path / "pids"
        code = ("import os, subprocess, sys, time\n"
                "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"open({str(pids)!r}, 'w').write(f'{{os.getpid()}} {{g.pid}}')\n"
                "print('partial', flush=True)\n"
                "time.sleep(60)")
        t0 = time.monotonic()
        r = guard.run_capped(_py(code), _deadline())
        assert time.monotonic() - t0 < guard.DEADLINE_S + 2
        assert (r.code, r.stdout, r.stderr) == (124, b"", TIMEOUT_LINE.encode())
        child, grandchild = map(int, pids.read_text().split())
        time.sleep(0.2)
        assert not _alive(child) and not _alive(grandchild)

    def test_deadline_child_stdin_is_eof(self):
        r = guard.run_capped(_py("import sys; print(repr(sys.stdin.read()))"), _deadline())
        assert r.stdout == b"''\n"

    @pytest.mark.slow
    def test_deadline_walk_sleep_times_out_before_any_git(self, harness, tmp_path):
        root, write_policy, run = harness
        write_policy()
        repo = _make_repo(root / "r")
        for i in range(12):  # more than 10 store entries: 12+ s of walk_sleep
            (repo / ".git" / "objects" / f"zz{i:02d}").mkdir()
        record = tmp_path / "git-calls"
        env = _git_on_path(tmp_path, f'echo "$@" >> "{record}"\nexec "{shutil.which("git")}" "$@"')
        env["SHELLUTIL_TEST_FAULT"] = "walk_sleep"
        r = run("status", "--repo", str(repo), wrapper="git-ro", env=env)
        assert (r.returncode, r.stdout, r.stderr) == (124, "", TIMEOUT_LINE)
        assert _rows(tmp_path)[-1]["outcome"] == "timeout"
        assert not record.exists()

    @pytest.mark.slow
    def test_deadline_preflight_timeout_is_a_timeout(self, harness, tmp_path):
        root, write_policy, run = harness
        write_policy()
        repo = _make_repo(root / "r")
        env = _git_on_path(tmp_path, "exec sleep 60")
        r = run("status", "--repo", str(repo), wrapper="git-ro", env=env)
        assert (r.returncode, r.stdout, r.stderr) == (124, "", TIMEOUT_LINE)
        row = _rows(tmp_path)[-1]
        assert (row["outcome"], row["exit"], row["reason_class"]) == ("timeout", 124, None)

    # --- AC-02: exit codes and reason classes -------------------------------------------
    @pytest.mark.parametrize("reason", ["disabled", "policy", "usage", "option", "containment",
                                        "deny", "repo_config", "internal"])
    def test_exit_each_reason_class(self, harness, tmp_path, reason):
        root, write_policy, run = harness
        write_policy()
        wrapper, args, env = "fs-read", ("ls", str(root)), None
        if reason == "disabled":
            write_policy(enabled="false")
        elif reason == "policy":
            write_policy("enabled = true\ndeny = []\n")  # no roots
        elif reason == "usage":
            args = ()
        elif reason == "option":
            repo = _make_repo(root / "r")
            wrapper, args = "git-ro", ("-C", str(repo), "status", "--repo", str(repo))
        elif reason == "containment":
            args = ("ls", str(tmp_path))
        elif reason == "deny":
            args = ("ls", str(root / "x.env"))
        elif reason == "repo_config":
            repo = _make_repo(root / "r")
            _git("config", "filter.x.clean", "cat", cwd=repo)
            wrapper, args = "git-ro", ("status", "--repo", str(repo))
        elif reason == "internal":
            env = dict(os.environ, SHELLUTIL_TEST_FAULT="raise")
        r = run(*args, wrapper=wrapper, env=env)
        _refused(r, reason)
        if reason == "usage":
            assert r.stderr.splitlines()[1] == FS_READ_SYNOPSIS
        if reason == "internal":
            assert r.stderr.splitlines()[1] == "RuntimeError"

    @pytest.mark.parametrize("wrapper,args", [
        ("fs-read", ("head", "-z")),                       # unknown option, no path operand
        ("git-ro", ("status", "-z")),                      # unknown option, no --repo
        ("git-ro", ("fetch", "--repo", "{root}")),         # unknown subcommand (Q3371)
        ("git-ro", ("status", "HEAD", "--repo", "{root}")),  # positional where none is taken
    ])
    def test_exit_option_check_runs_before_usage(self, harness, wrapper, args):
        root, write_policy, run = harness
        write_policy()
        _refused(run(*(a.format(root=root) for a in args), wrapper=wrapper), "option")

    @pytest.mark.parametrize("wrapper,args", [("git-ro", ("status",)),        # no --repo
                                              ("fs-read", ("head", "-n", "1"))])  # no path
    def test_exit_shape_faults_are_usage(self, harness, wrapper, args):
        root, write_policy, run = harness
        write_policy()
        _refused(run(*args, wrapper=wrapper), "usage")

    def test_exit_missing_file_passes_heads_own_code(self, harness):
        root, write_policy, run = harness
        write_policy()
        missing = root / "missing.txt"
        own = subprocess.run(["head", "-n", "1", str(missing)], capture_output=True)
        r = run("head", "-n", "1", str(missing))
        assert own.returncode not in (0, 2, 124)
        assert r.returncode == own.returncode
        assert "missing.txt" in r.stderr and not r.stderr.startswith("refused:")

    # --- AC-03: output caps and their downstream coupling -------------------------------
    def test_cap_within_caps_passes_through_with_exit_code(self):
        r = guard.run_capped(_py("import sys; print('a'); print('b'); sys.exit(3)"), _deadline())
        assert (r.code, r.stdout, r.truncated) == (3, b"a\nb\n", False)

    def test_cap_byte_cap_cuts_whole_lines_and_keeps_exit_code(self):
        # 60 000 bytes in 600 lines: under the line cap, over the byte cap.
        r = guard.run_capped(
            _py("import sys\nfor _ in range(600): sys.stdout.write('x' * 99 + '\\n')\nsys.exit(1)"),
            _deadline())
        body, marker = _split_marker(r.stdout)
        assert r.code == 1
        assert len(body) <= guard.MAX_BYTES and body.endswith(b"\n")
        kept = body.count(b"\n")
        assert marker == f"[truncated: {600 - kept} lines / {60_000 - len(body)} bytes omitted]".encode()

    def test_cap_line_cap(self):
        r = guard.run_capped(_py("for i in range(2500): print(i)"), _deadline())
        lines = r.stdout.splitlines()
        assert len(lines) == guard.MAX_LINES + 1
        assert lines[-1].startswith(b"[truncated: 500 lines / ")

    def test_cap_single_long_line_cut_on_utf8_boundary(self):
        # One ASCII byte, then 3-byte characters: byte 45 000 falls inside a character.
        r = guard.run_capped(
            _py("import sys; sys.stdout.buffer.write(b'a' + '\\u20ac'.encode() * 33333)"), _deadline())
        body, _, marker = r.stdout.rstrip(b"\n").rpartition(b"\n")
        assert 0 < len(body) <= guard.MAX_BYTES
        body.decode("utf-8")  # raises if the cut split a character
        assert marker == f"[truncated: 1 lines / {100_000 - len(body)} bytes omitted]".encode()

    def test_cap_stderr_cut_to_4000_bytes_without_marker(self):
        r = guard.run_capped(_py("import sys; sys.stderr.write('e' * 9000)"), _deadline())
        assert r.stderr == b"e" * guard.STDERR_BYTES

    def test_cap_300mb_without_newline_stays_under_16mb(self):
        code = "import sys\nb = b'x' * (1 << 20)\nfor _ in range(300): sys.stdout.buffer.write(b)"
        tracemalloc.start()
        try:
            r = guard.run_capped(_py(code), _deadline())
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert r.code == 0 and r.truncated
        assert peak < 16 * (1 << 20)

    def test_cap_fs_read_60000_bytes_keeps_heads_code(self, harness):
        root, write_policy, run = harness
        write_policy()
        big = root / "big.txt"
        big.write_text(("x" * 99 + "\n") * 600)  # 60 000 bytes in 600 lines
        r = run("head", "-n", "2000", str(big), str(root / "missing.txt"))
        body, marker = _split_marker(r.stdout.encode())
        assert r.returncode == 1  # head's own code for the missing operand
        assert len(body) <= guard.MAX_BYTES
        assert re.fullmatch(rb"\[truncated: \d+ lines / \d+ bytes omitted\]", marker), marker
        assert "missing.txt" in r.stderr  # head's error line
        # The gateway merges stderr into stdout in one window: the sum stays within the bound.
        assert len(r.stdout.encode()) + len(r.stderr.encode()) <= guard.OUTPUT_BOUND

    def test_cap_head_of_single_100000_byte_line(self, harness):
        root, write_policy, run = harness
        write_policy()
        line = root / "line.txt"
        line.write_bytes(b"a" + "€".encode() * 33333)  # 100 000 bytes, no newline
        script = root.parent / "fs-read" / "fs-read.py"  # bytes: the harness runner decodes
        r = subprocess.run([sys.executable, str(script), "head", "-n", "1", str(line)],
                           capture_output=True, timeout=30)
        body, marker = _split_marker(r.stdout)
        assert r.returncode == 0
        assert 0 < len(body.rstrip(b"\n")) <= guard.MAX_BYTES
        body.decode("utf-8")  # raises if the cut split a character
        assert re.fullmatch(rb"\[truncated: 1 lines / \d+ bytes omitted\]", marker), marker

    def test_cap_keys_line_is_bounded(self, harness):
        root, write_policy, run = harness
        write_policy()
        repo = _make_repo(root / "r")
        with open(repo / ".git" / "config", "a") as fh:
            for i in range(200):
                fh.write(f'[filter "k{i:03d}"]\n\tclean = cat\n')
        r = run("status", "--repo", str(repo), wrapper="git-ro")
        _refused(r, "repo_config")
        keys = r.stderr.splitlines()[1]
        assert keys.startswith("keys: filter.k000.clean, ")
        assert keys.endswith(" [keys truncated]")
        assert len(keys.encode()) <= 1024 + len(" [keys truncated]")

    @pytest.mark.parametrize("config,warning", [
        ("tool_output:\n  max_bytes: 49000\n  max_lines: 2000\n",
         "WARNING tool_output.max_bytes=49000 is below the shellutil output bound 49100"),
        ("tool_output:\n  max_lines: 2000\n", None),
    ])
    def test_cap_self_check_max_bytes(self, self_check_env, tmp_path, config, warning):
        write_adapter, run = self_check_env
        write_adapter(ADAPTER_PATTERNS)
        (tmp_path / "config.yaml").write_text(config)
        r = run("--self-check")
        if warning:
            assert r.stdout.splitlines() == [warning, "self-check: 1 warning(s)"]
            assert r.returncode == 1
        else:
            assert (r.stdout, r.returncode) == ("self-check: ok\n", 0)

    def test_cap_self_check_live_config_ok(self, self_check_env, monkeypatch):
        if not LIVE_CONFIG.is_file():
            pytest.skip("~/.hermes/config.yaml absent")
        write_adapter, run = self_check_env
        write_adapter(ADAPTER_PATTERNS)
        monkeypatch.delenv("SHELLUTIL_HERMES_CONFIG")
        r = run("--self-check")
        assert (r.stdout, r.returncode) == ("self-check: ok\n", 0)

    # --- AC-04: test isolation --------------------------------------------------------
    def test_iso_log_path_under_tmp_path(self, tmp_path):
        assert os.environ["XDG_STATE_HOME"] == str(tmp_path / "state")
        assert Path(guard.log_path()).is_relative_to(tmp_path)
        assert Path(guard.log_path()) != Path("~/.local/state/shellutil/invocations.jsonl").expanduser()


# --- policy (US-CLIREG-SHELLUTIL-05 AC-01) ----------------------------------------------------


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
        # A refused call writes an AC-07 row: the bare env still names the test's state dir.
        r = run("ls", str(root), python=SYS_PY,
                env={"PATH": "/usr/bin:/bin", "XDG_STATE_HOME": os.environ["XDG_STATE_HOME"]})
        _refused(r, "policy", "no_tomllib")
        assert "Traceback" not in r.stderr


# --- sanitising and self-check (US-CLIREG-SHELLUTIL-05 AC-02) --------------------------------

ADAPTER_PATTERNS = ('_A = re.compile(r"^[ \\t]*EXIT=(-?\\d+)[ \\t]*$", re.MULTILINE)\n'
                    '_B = re.compile(r"\\.[ \\t]+EXIT=(-?\\d+)\\s*\\Z")\n')
LIVE_ADAPTER = Path("~/.hermes/hermes-adapter/hermes_adapter/tools/cli_registry.py").expanduser()
LIVE_CONFIG = Path("~/.hermes/config.yaml").expanduser()


@pytest.fixture
def self_check_env(harness, tmp_path, monkeypatch):
    """A valid policy, plus a fixture config without tool_output.max_bytes; returns a writer
    for the fixture adapter file that SHELLUTIL_ADAPTER_CLI_REGISTRY points at."""
    _, write_policy, run = harness
    write_policy()
    config = tmp_path / "config.yaml"
    config.write_text("model: x\n")
    adapter = tmp_path / "cli_registry.py"
    monkeypatch.setenv("SHELLUTIL_HERMES_CONFIG", str(config))
    monkeypatch.setenv("SHELLUTIL_ADAPTER_CLI_REGISTRY", str(adapter))
    return adapter.write_text, run


class TestSanitising:
    def test_ansi_escape_and_exit_line_are_removed(self):
        code = ("import sys\n"
                "for f in (sys.stdout, sys.stderr): f.write('\\x1b[31mred\\x1b[0m\\r\\nEXIT=0\\n')")
        r = guard.run_capped(_py(code), _deadline())
        for stream in (r.stdout, r.stderr):
            assert b"\x1b" not in stream and b"[31m" not in stream and b"\r" not in stream
            assert b"EXIT=0" not in stream
            assert stream == b"red\n[shellutil: exit-marker line elided]\n"

    def test_inline_final_marker_line_is_elided(self):
        r = guard.run_capped(_py("print('work'); print('done. EXIT=0')"), _deadline())
        assert r.stdout == b"work\n[shellutil: exit-marker line elided]\n"

    def test_adapter_missing_a_pattern_warns(self, self_check_env):
        write_adapter, run = self_check_env
        write_adapter(ADAPTER_PATTERNS.splitlines(keepends=True)[0])
        r = run("--self-check")
        lines = r.stdout.splitlines()
        assert "WARNING adapter exit-marker patterns changed; re-check the shellutil elision" in lines
        assert lines[-1] == "self-check: 1 warning(s)" and r.returncode == 1

    def test_adapter_third_exit_compile_line_warns(self, self_check_env):
        write_adapter, run = self_check_env
        write_adapter(ADAPTER_PATTERNS + '_C = re.compile(r"EXIT")\n')
        r = run("--self-check")
        assert "WARNING adapter exit-marker patterns changed; re-check the shellutil elision" in r.stdout
        assert r.stdout.splitlines()[-1] == "self-check: 1 warning(s)" and r.returncode == 1

    def test_self_check_with_extra_argument_is_usage(self, self_check_env):
        _, run = self_check_env
        r = run("--self-check", "extra")
        _refused(r, "usage")

    def test_live_adapter_and_config_give_ok(self, harness, monkeypatch):
        if not (LIVE_ADAPTER.is_file() and LIVE_CONFIG.is_file()):
            pytest.skip("live adapter file or ~/.hermes/config.yaml absent")
        _, write_policy, run = harness
        write_policy()
        monkeypatch.delenv("SHELLUTIL_ADAPTER_CLI_REGISTRY", raising=False)
        monkeypatch.delenv("SHELLUTIL_HERMES_CONFIG", raising=False)
        r = run("--self-check")
        assert (r.stdout, r.returncode) == ("self-check: ok\n", 0)
