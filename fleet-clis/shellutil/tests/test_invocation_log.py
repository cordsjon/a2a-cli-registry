"""shellutil invocation log, detection query and README (US-CLIREG-SHELLUTIL-07 AC-01).

Runs by explicit path, as fleet-clis/md2pdf/tests do; pyproject testpaths do not collect
it. Every test writes its rows under tmp_path: the autouse fixture sets XDG_STATE_HOME,
and the harness asserts the wrappers' resolved log path lies under tmp_path before any
call. The jq test skips, not passes, when jq is absent.
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

FLEET = Path(__file__).resolve().parents[2]
README = FLEET / "shellutil" / "README.md"
GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
TS_RE = re.compile(r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z\Z")
FIELDS = ("ts", "wrapper", "subcommand", "argv", "outcome", "reason_class", "exit", "detail")
DETECT = ("jq -cR 'fromjson? | select(.outcome==\"refused\" and (.reason_class==\"deny\" or "
          ".reason_class==\"containment\" or .reason_class==\"repo_config\" or "
          "(.reason_class==\"option\" and .detail==\"type:blob\")))' "
          "\"${XDG_STATE_HOME:-$HOME/.local/state}/shellutil/invocations.jsonl\"")


@pytest.fixture(autouse=True)
def _state_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def _git(*args, cwd=None):
    r = subprocess.run(["git", *GIT_ID, *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.fixture
def harness(tmp_path):
    """Copies of shellutil and both wrappers, one policy root, a runner and a log reader."""
    for d in ("shellutil", "fs-read", "git-ro"):
        shutil.copytree(FLEET / d, tmp_path / d,
                        ignore=shutil.ignore_patterns("tests", "__pycache__", "policy.toml", "seed"))
    root = tmp_path / "root"
    root.mkdir()
    policy = tmp_path / "shellutil" / "policy.toml"
    policy.write_text(f'enabled = true\nroots = ["{root}"]\n'
                      'deny = ["**/.env", "**/.env.*", "**/*.env"]\n')
    log = tmp_path / "state" / "shellutil" / "invocations.jsonl"

    def run(wrapper, *args):
        script = tmp_path / wrapper / f"{wrapper}.py"
        return subprocess.run([sys.executable, str(script), *args], capture_output=True,
                              text=True, timeout=30, cwd=str(root))

    def rows():
        return [json.loads(ln) for ln in log.read_text().splitlines()] if log.exists() else []

    for wrapper in ("fs-read", "git-ro"):  # the resolved log path, before the first call
        help_lines = run(wrapper, "--help").stdout.splitlines()
        assert f"log: {log}" in help_lines and str(log).startswith(str(tmp_path))
    return root, policy, log, run, rows


def _git_ro_rows(root, run):
    """Four git-ro calls: an ok log, a blob show, a core.pager repo and an unreadable config."""
    repo = root / "r"
    repo.mkdir()
    _git("init", "-q", str(repo))
    (repo / "f.txt").write_text("f\n")
    _git("add", "f.txt", cwd=repo)
    _git("commit", "-qm", "c", "--", "f.txt", cwd=repo)
    blob = _git("rev-parse", "HEAD:f.txt", cwd=repo)
    assert run("git-ro", "log", "--oneline", "-n", "1", "--repo", str(repo)).returncode == 0
    assert run("git-ro", "show", blob, "--repo", str(repo)).returncode == 2
    _git("config", "core.pager", "cat", cwd=repo)
    assert run("git-ro", "status", "--repo", str(repo)).returncode == 2
    bad = root / "bad"
    bad.mkdir()
    _git("init", "-q", str(bad))
    (bad / ".git" / "config").write_text("[core\nnot a config\n")
    assert run("git-ro", "status", "--repo", str(bad)).returncode == 2


# Test names carry the AC they prove: test_row_ (AC-01), test_detect_ (AC-02),
# test_docs_ (AC-03), so each verify line selects its own tests with -k.

class TestRows:
    def test_row_ok_contract(self, harness):
        root, _, _, run, rows = harness
        before = time.time()
        r = run("fs-read", "ls", str(root))
        after = time.time()
        assert r.returncode == 0, r.stderr
        (row,) = rows()
        assert set(FIELDS) <= set(row)
        assert TS_RE.match(row["ts"])
        ts = datetime.datetime.strptime(row["ts"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
        assert int(before * 1000) / 1000 <= ts <= after
        assert {k: row[k] for k in FIELDS[1:]} == {
            "wrapper": "fs-read", "subcommand": "ls", "argv": ["ls", str(root)], "outcome": "ok",
            "reason_class": None, "exit": 0, "detail": None}

    def test_row_one_per_call_including_refusals(self, harness):
        root, _, _, run, rows = harness
        # Unknown subcommand with a - token: `option` (06 AC-02: the option check runs first).
        calls = [("ls", str(root)), (), ("frob", "-x"), ("ls", str(root / ".env")), ("ls", "/etc")]
        for args in calls:
            run("fs-read", *args)
        got = [(r["subcommand"], r["outcome"], r["reason_class"], r["exit"]) for r in rows()]
        assert got == [("ls", "ok", None, 0), (None, "refused", "usage", 2),
                       (None, "refused", "option", 2), ("ls", "refused", "deny", 2),
                       ("ls", "refused", "containment", 2)]
        assert [r["argv"] for r in rows()] == [list(a) for a in calls]

    def test_row_policy_carries_the_cause(self, harness):
        root, policy, _, run, rows = harness
        policy.write_text("enabled = [\n")
        r = run("fs-read", "ls", str(root))
        assert r.returncode == 2 and r.stderr.startswith("refused: policy\ncause: parse")
        assert [(x["subcommand"], x["reason_class"], x["detail"]) for x in rows()] == [
            ("ls", "policy", "parse")]  # subcommand is argv[0] wherever the call ended

    def test_row_git_ro_ok_repo_config_and_blob(self, harness):
        root, _, _, run, rows = harness
        _git_ro_rows(root, run)
        got = [(r["wrapper"], r["subcommand"], r["outcome"], r["reason_class"], r["exit"],
                r["detail"]) for r in rows()]
        assert got == [("git-ro", "log", "ok", None, 0, None),
                       ("git-ro", "show", "refused", "option", 2, "type:blob"),
                       ("git-ro", "status", "refused", "repo_config", 2, "core.pager"),
                       ("git-ro", "status", "refused", "repo_config", 2, "unreadable")]

    def test_row_long_repo_config_detail_is_capped_under_4096_bytes(self, harness):
        root, _, log, run, _ = harness
        repo = root / "r"
        repo.mkdir()
        _git("init", "-q", str(repo))
        with open(repo / ".git" / "config", "a") as fh:
            fh.writelines(f'[filter "f{n}"]\n\tclean = cat\n' for n in range(300))
        assert run("git-ro", "status", "--repo", str(repo)).returncode == 2
        (line,) = log.read_bytes().splitlines(keepends=True)
        assert len(line) < 4096
        row = json.loads(line)
        assert row["reason_class"] == "repo_config" and row["detail"].endswith("[detail truncated]")

    def test_row_timeout(self, harness):
        root, _, _, run, rows = harness
        fifo = root / "fifo"
        os.mkfifo(fifo)  # head blocks opening a FIFO with no writer: the 10 s deadline fires
        r = run("fs-read", "head", str(fifo))
        assert (r.returncode, r.stdout, r.stderr) == (124, "", "timeout: 10 s\n")
        (row,) = rows()
        assert (row["outcome"], row["reason_class"], row["exit"], row["detail"]) == (
            "timeout", None, 124, None)

    def test_row_none_for_help_and_self_check(self, harness):
        _, _, log, run, _ = harness
        for wrapper in ("fs-read", "git-ro"):
            run(wrapper, "--help")
            run(wrapper, "--self-check")
        assert not log.exists()

    def test_row_long_argv_token_is_truncated_under_4096_bytes(self, harness):
        _, _, log, run, _ = harness
        run("fs-read", "ls", "x" * 5000)
        (line,) = log.read_bytes().splitlines(keepends=True)
        assert len(line) < 4096
        argv = json.loads(line)["argv"]
        assert argv[0] == "ls" and argv[1].startswith("xxx") and argv[-1] == "[argv truncated]"

    def test_row_unwritable_state_dir_refuses_internal_without_row(self, harness):
        root, _, log, run, _ = harness
        log.parent.mkdir(parents=True)
        log.write_text('{"prior":1}\n')
        log.chmod(0o400)
        log.parent.chmod(0o500)
        try:
            r = run("fs-read", "ls", str(root))
            assert (r.returncode, r.stdout, r.stderr) == (2, "", "refused: internal\nLogAppendError\n")
            assert log.read_text() == '{"prior":1}\n'
        finally:
            log.parent.chmod(0o700)
            log.chmod(0o600)

    @pytest.mark.parametrize("wrapper", ["fs-read", "git-ro"])
    def test_docs_help_prints_policy_and_log_paths(self, harness, tmp_path, wrapper):
        _, policy, log, run, _ = harness
        lines = run(wrapper, "--help").stdout.splitlines()
        assert f"policy: {os.path.realpath(policy)}" in lines and f"log: {log}" in lines
        assert os.path.isabs(str(log))


# --- in-process: ordering against output, and the internal row --------------------------------

@pytest.fixture
def load(harness, tmp_path, monkeypatch):
    """Import a copied wrapper in-process with its own copied guard module."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    saved = sys.modules.pop("guard", None)

    def _load(wrapper):
        spec = importlib.util.spec_from_file_location(
            f"wrapper_{wrapper.replace('-', '_')}", tmp_path / wrapper / f"{wrapper}.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    yield _load
    sys.modules.pop("guard", None)
    if saved is not None:
        sys.modules["guard"] = saved


class _Stream:
    def __init__(self, events, name):
        self.events, self.name, self.buffer = events, name, self

    def write(self, data):
        self.events.append(self.name)
        return len(data)

    def flush(self):
        pass


def _record(mod, monkeypatch):
    """One ordered event list: `log` from a pass-through spy on the real log_row, `fd1` and
    `fd2` from writes to stdout and stderr, through sys.stdout/sys.stderr or os.write."""
    events, real_log, real_write = [], mod.guard.log_row, os.write

    def spy(row):
        real_log(row)
        events.append("log")

    def write(fd, data):
        if fd in (1, 2):
            events.append(f"fd{fd}")
            return len(data)
        return real_write(fd, data)

    monkeypatch.setattr(mod.guard, "log_row", spy)
    monkeypatch.setattr(os, "write", write)
    monkeypatch.setattr(sys, "stdout", _Stream(events, "fd1"))
    monkeypatch.setattr(sys, "stderr", _Stream(events, "fd2"))
    return events


def test_row_is_logged_before_any_output(harness, load, monkeypatch):
    root, _, _, _, rows = harness
    mod = load("fs-read")
    events = _record(mod, monkeypatch)
    assert mod.main(["ls", str(root)]) == 0
    assert events[0] == "log" and "fd1" in events
    events.clear()
    assert mod.main(["ls", "/etc"]) == 2
    assert events[0] == "log" and "fd2" in events
    assert [r["outcome"] for r in rows()] == ["ok", "refused"]


def test_row_internal_names_the_exception_class(harness, load, monkeypatch):
    root, _, _, _, rows = harness
    mod = load("fs-read")

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(mod.guard, "run_capped", boom)
    _record(mod, monkeypatch)
    assert mod.main(["ls", str(root)]) == 2
    (row,) = rows()
    assert (row["outcome"], row["reason_class"], row["exit"], row["detail"]) == (
        "refused", "internal", 2, "RuntimeError")


def test_row_internal_handler_skips_the_row_for_log_append_error(harness, load, monkeypatch):
    _, _, _, _, rows = harness
    mod = load("fs-read")
    events = _record(mod, monkeypatch)
    inv = mod.guard.Invocation("fs-read", ["ls", "x"], {"ls"})
    assert mod.guard.internal(RuntimeError(), inv) == 2
    assert [(r["reason_class"], r["detail"]) for r in rows()] == [("internal", "RuntimeError")]
    events.clear()
    assert mod.guard.internal(mod.guard.LogAppendError("short write"), inv) == 2
    assert len(rows()) == 1 and "log" not in events  # a failed append is never retried


def test_row_append_is_one_write(harness, load, monkeypatch):
    _, _, log, _, rows = harness
    mod = load("fs-read")
    inv = mod.guard.Invocation("fs-read", ["ls", "x" * 5000], {"ls"})
    writes, real_write = [], os.write

    def spy(fd, data):
        writes.append(len(data))
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", spy)
    mod.guard.log_row(inv.row("ok", None, 0, None))
    monkeypatch.setattr(os, "write", real_write)
    assert writes == [log.stat().st_size] and writes[0] < 4096 and len(rows()) == 1


# --- detection query and README ----------------------------------------------------------------

def _fixture_row(**kw):
    row = {"ts": "2026-12-14T21:00:00.000Z", "wrapper": "fs-read", "subcommand": "ls",
           "argv": ["ls", "x"], "outcome": "refused", "reason_class": None, "exit": 2,
           "detail": None}
    row.update(kw)
    return row


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")
def test_detect_fixture_log_lists_exactly_the_compromise_rows(tmp_path):
    rows = [_fixture_row(outcome="ok", exit=0, added_later="ignored"),
            _fixture_row(reason_class="usage", subcommand=None),
            _fixture_row(reason_class="deny"),
            _fixture_row(reason_class="containment"),
            _fixture_row(wrapper="git-ro", subcommand="status", reason_class="repo_config",
                         detail="core.pager"),
            _fixture_row(wrapper="git-ro", subcommand="show", reason_class="option",
                         detail="type:blob")]
    log = tmp_path / "state" / "shellutil" / "invocations.jsonl"
    log.parent.mkdir(parents=True)
    lines = [json.dumps(r) + "\n" for r in rows]
    lines.insert(3, "not json {\n")  # a damaged line is skipped, the rows after it still listed
    log.write_text("".join(lines))
    r = subprocess.run(["bash", "-c", DETECT], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert [json.loads(ln) for ln in r.stdout.splitlines()] == rows[2:]


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")
def test_detect_real_wrapper_rows(harness):
    root, _, _, run, _ = harness
    _git_ro_rows(root, run)
    run("fs-read", "ls", str(root))
    run("fs-read", "ls", str(root / ".env"))
    run("fs-read", "ls", "/etc")
    listed = subprocess.run(["bash", "-c", DETECT], capture_output=True, text=True, timeout=30)
    assert listed.returncode == 0, listed.stderr
    assert [(r["wrapper"], r["reason_class"], r["detail"])
            for r in map(json.loads, listed.stdout.splitlines())] == [
        ("git-ro", "option", "type:blob"), ("git-ro", "repo_config", "core.pager"),
        ("git-ro", "repo_config", "unreadable"), ("fs-read", "deny", None),
        ("fs-read", "containment", None)]


def test_docs_readme_states_query_kill_switch_and_schema_without_host_details():
    text = README.read_text()
    assert DETECT in text and "brew install jq" in text and "enabled = false" in text
    assert all(f"`{f}`" in text for f in FIELDS) and "[argv truncated]" in text
    assert "[detail truncated]" in text and "unredacted" in text and "not tamper-proof" in text
    assert "/Users/" not in text
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", text)
