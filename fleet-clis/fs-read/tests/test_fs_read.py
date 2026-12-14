"""fs-read wrapper (US-CLIREG-SHELLUTIL-04 AC-01): the five allowlisted subcommands,
realpath containment, the deny re-check of find results, the output caps and the deadline.

Runs by explicit path, as fleet-clis/md2pdf/tests do; pyproject testpaths do not collect it:

    .venv/bin/python -m pytest -q -- fleet-clis/fs-read/tests/test_fs_read.py

Each test runs a copy of shellutil and fs-read under tmp_path, with a fixture policy.toml
beside the copied guard.py whose one root is a tmp_path directory.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

FLEET = Path(__file__).resolve().parents[2]
SYNOPSIS = "usage: fs-read.py <ls|find|head|tail|wc> [options] <path> ..."
BASENAME_DENY = ["**/.env", "**/.env.*", "**/*.env", "**/*.pem", "**/*.key"]


@pytest.fixture(autouse=True)
def _state_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


@pytest.fixture
def harness(tmp_path):
    """Copies of shellutil and fs-read, one policy root (tmp_path/root) and a runner."""
    for d in ("shellutil", "fs-read"):
        shutil.copytree(FLEET / d, tmp_path / d,
                        ignore=shutil.ignore_patterns("tests", "__pycache__", "policy.toml", "seed"))
    root = tmp_path / "root"
    root.mkdir()
    deny = BASENAME_DENY + [f"{root}/secrets/**"]
    text = f"enabled = true\nroots = {[str(root)]!r}\ndeny = {deny!r}\n"
    (tmp_path / "shellutil" / "policy.toml").write_text(text.replace("'", '"'))

    def run(*args, timeout=30):
        script = tmp_path / "fs-read" / "fs-read.py"
        return subprocess.run([sys.executable, str(script), *args], capture_output=True,
                              text=True, timeout=timeout)

    return root, run


def _refused(r, reason):
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert r.stderr.splitlines()[0] == f"refused: {reason}", r.stderr


# --- help and usage ----------------------------------------------------------------------

def test_help_exits_zero_with_synopsis_on_stdout(harness):
    _, run = harness
    r = run("--help")
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines()[0] == SYNOPSIS  # policy and log paths follow (SHELLUTIL-07)


def test_usage_refusal_prints_synopsis_as_second_line(harness):
    root, run = harness
    r = run("head", "-n", "1")  # no path operand
    _refused(r, "usage")
    assert r.stderr.splitlines()[1] == SYNOPSIS


def test_unknown_subcommand_is_refused(harness):
    root, run = harness
    r = run("cat", str(root))
    assert r.returncode == 2
    assert r.stderr.startswith("refused: ")


# --- the allowlisted surface works ---------------------------------------------------------

def test_ls_lists_entries(harness):
    root, run = harness
    (root / "a.txt").write_text("a\n")
    (root / "b.txt").write_text("b\n")
    r = run("ls", "-1", str(root))
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["a.txt", "b.txt"]


def test_head_tail_and_wc(harness):
    root, run = harness
    f = root / "lines.txt"
    f.write_text("".join(f"line{i}\n" for i in range(1, 11)))
    assert run("head", "-n", "2", str(f)).stdout == "line1\nline2\n"
    assert run("tail", "-n", "1", str(f)).stdout == "line10\n"
    r = run("wc", "-l", str(f))
    assert r.returncode == 0, r.stderr
    assert r.stdout.split()[0] == "10"


def test_find_by_name_and_type(harness):
    root, run = harness
    (root / "d").mkdir()
    (root / "d" / "syllabus-1.md").write_text("x\n")
    (root / "d" / "other.md").write_text("x\n")
    r = run("find", str(root), "-maxdepth", "3", "-type", "f", "-name", "syllabus*")
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == [str(root / "d" / "syllabus-1.md")]


def test_find_iname(harness):
    root, run = harness
    (root / "README.MD").write_text("x\n")
    r = run("find", str(root), "-iname", "readme.md")
    assert r.stdout.splitlines() == [str(root / "README.MD")]


def test_find_does_not_follow_symlinks(harness, tmp_path):
    root, run = harness
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "hidden.txt").write_text("x\n")
    (root / "link").symlink_to(outside, target_is_directory=True)
    r = run("find", str(root), "-name", "hidden.txt")
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""


# --- options outside the allowlist ----------------------------------------------------------

@pytest.mark.parametrize("pred", ["-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint",
                                  "-fprint0", "-fprintf", "-fls", "-L", "-H", "-newer", "-path"])
def test_disallowed_find_predicate_is_refused(harness, pred):
    root, run = harness
    r = run("find", str(root), pred, "x")
    _refused(r, "option")
    assert r.stderr.splitlines()[1] == f"token: {pred}"


@pytest.mark.parametrize("args", [
    ["-maxdepth", "11"], ["-maxdepth", "x"], ["-type", "l"], ["-name"],
])
def test_find_option_values_are_bounded(harness, args):
    root, run = harness
    _refused(run("find", str(root), *args), "option")


@pytest.mark.parametrize("sub,opt", [("tail", "-f"), ("tail", "-F"), ("tail", "-r"),
                                     ("head", "-c"), ("ls", "-R"), ("wc", "-m")])
def test_disallowed_flag_is_refused(harness, sub, opt):
    root, run = harness
    f = root / "f.txt"
    f.write_text("x\n")
    _refused(run(sub, opt, str(f)), "option")


@pytest.mark.parametrize("value", ["2001", "+5", "-1", "1k", ""])
def test_line_count_is_bounded(harness, value):
    root, run = harness
    f = root / "f.txt"
    f.write_text("x\n")
    _refused(run("head", "-n", value, str(f)), "option")


# --- containment and deny -------------------------------------------------------------------

def test_symlink_to_denied_file_is_deny(harness):
    root, run = harness
    (root / "sub").mkdir()
    (root / "sub" / ".env").write_text("SECRET=1\n")
    (root / "notes.txt").symlink_to(root / "sub" / ".env")
    r = run("head", "-n", "1", str(root / "notes.txt"))
    _refused(r, "deny")
    assert "SECRET" not in r.stdout + r.stderr


def test_symlink_outside_roots_is_containment(harness, tmp_path):
    root, run = harness
    outside = tmp_path / "outside.txt"
    outside.write_text("x\n")
    (root / "python3").symlink_to(outside)
    _refused(run("head", "-n", "1", str(root / "python3")), "containment")


@pytest.mark.parametrize("rel", ["root-x/f", "root.db"])
def test_root_name_sibling_is_containment(harness, tmp_path, rel):
    root, run = harness
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x\n")
    _refused(run("head", "-n", "1", str(target)), "containment")


@pytest.mark.parametrize("rel", [".env", ".env.local", "prod.env", "server.pem", "id.key",
                                 "secrets/token.txt"])
def test_each_deny_pattern_refuses(harness, rel):
    root, run = harness
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("SECRET=1\n")
    for sub in ("head", "tail", "wc"):
        args = [sub, "-n", "1"] if sub != "wc" else [sub, "-l"]
        _refused(run(*args, str(target)), "deny")


def test_find_omits_denied_files(harness):
    root, run = harness
    (root / "d").mkdir()
    (root / "d" / ".env").write_text("x\n")
    (root / "d" / "keep.txt").write_text("x\n")
    r = run("find", str(root / "d"), "-type", "f")
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == [str(root / "d" / "keep.txt")]


def test_find_start_outside_roots_is_containment(harness, tmp_path):
    root, run = harness
    _refused(run("find", str(tmp_path), "-name", "x"), "containment")


def test_ls_lists_denied_name_but_head_refuses_it(harness):
    root, run = harness
    (root / ".env").write_text("SECRET=1\n")
    r = run("ls", "-a", str(root))
    assert r.returncode == 0, r.stderr
    assert ".env" in r.stdout.split()
    r = run("head", "-n", "1", str(root / ".env"))
    _refused(r, "deny")
    assert "SECRET" not in r.stdout


# --- caps and deadline ------------------------------------------------------------------------

def test_line_cap_truncation_marker(harness):
    root, run = harness
    d = root / "many"
    d.mkdir()
    for i in range(2005):
        (d / f"f{i:05d}").touch()
    r = run("ls", "-1", str(d))
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert len(lines) == 2001
    assert lines[-1].startswith("[truncated: 5 lines / ")


def test_byte_cap_truncation_marker(harness):
    root, run = harness
    f = root / "wide.txt"
    f.write_text(("y" * 999 + "\n") * 60)  # 60 000 bytes, over the 48 000-byte cap
    r = run("head", "-n", "60", str(f))
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert lines[-1] == "[truncated: 12 lines / 12000 bytes omitted]"
    assert len(lines) == 49


@pytest.mark.slow
def test_timeout_exits_124(harness):
    root, run = harness
    fifo = root / "pipe"
    os.mkfifo(fifo)
    r = run("head", "-n", "1", str(fifo), timeout=30)
    assert r.returncode == 124, (r.stdout, r.stderr)
    assert r.stdout == ""
    assert r.stderr.strip() == "timeout: 10 s"
