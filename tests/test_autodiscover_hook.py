"""US-CLIREG-AUTODISCOVER-10: the post-commit hook routes through proposals, and
registrations made before the change are not touched.

AC-01 -- section 2 of the governance post-commit hook no longer calls
``register_cli.py`` and writes no registry table itself. It reads the commit's
paths in the COMMITTING checkout and starts a detached ``autodiscover`` run.

AC-02 -- the live ``manual-register`` rows (240 on 2026-12-22, 158 of them under
``00_Governance/scripts/``; the story measured 162/113 on 2026-11-09, so the
assertions below pin INVARIANCE, not those literals) are not modified, disabled,
deleted or converted, and the first real ``autodiscover`` run reports each one
it detects as ``already_registered``.

The hook is exercised as a real hook: a scratch repo's ``core.hooksPath`` holds
a ``post-commit`` symlink to the shipped ``githooks/cli-autodiscover-post-commit``,
so the file the operator splices is the file these tests run. For AC-01 ``<bin>``
is a stub that records its argv, sleeps, then writes a done marker -- that gap is
what proves the commit did not wait for the scan. For AC-02 ``<bin>`` is this
checkout's real CLI, run against a copy of the live registry.
"""
import ast
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "githooks" / "cli-autodiscover-post-commit"
STEP = REPO / "scripts" / "autodiscover_post_commit.py"
LIVE_DB = Path("~/.hermes/cli-registry.db").expanduser()

#: argv the detached run must receive, verbatim. Nothing from the commit appears
#: in it -- that is the ingress claim of AC-01.
EXPECTED_ARGV = [
    "autodiscover", "--now", "--project", "00_Governance",
    "--trigger", "post-commit", "--retry-locked", "3",
]

STARTED = ("post-commit: cli autodiscover started for 00_Governance; "
           "new CLIs need a2a-cli-registry proposals --approve")

STUB_TEMPLATE = """\
#!{python}
import pathlib, sys, time
pathlib.Path({argv_file!r}).write_text("\\n".join(sys.argv[1:]))
{body}
"""


def _stub(tmp_path, *, body=None, name="a2a-cli-registry"):
    """A fake `a2a-cli-registry`. Records argv, then sleeps 10 s and writes a
    done marker -- so a commit that returns before the marker exists proves the
    hook did not wait."""
    argv_file = tmp_path / "stub-argv.txt"
    done = tmp_path / "stub-done.txt"
    default = f"time.sleep(10)\npathlib.Path({str(done)!r}).write_text('done')\n"
    path = tmp_path / name
    path.write_text(STUB_TEMPLATE.format(
        python=sys.executable, argv_file=str(argv_file),
        body=default if body is None else body,
    ))
    path.chmod(0o755)
    return path, argv_file, done


def _scratch_repo(tmp_path, env):
    """A git repo whose only hook is the shipped file, wired the way an operator
    wires it: core.hooksPath -> a dir holding a `post-commit` symlink."""
    repo = tmp_path / "scratch"
    (repo / "scripts").mkdir(parents=True)
    (repo / "docs").mkdir()
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "post-commit").symlink_to(HOOK)

    _git(repo, "init", "-q", env=env)
    _git(repo, "config", "core.hooksPath", str(hooks), env=env)
    # HOME is redirected per test, so there is no global identity to fall back on.
    _git(repo, "config", "user.email", "test@example.invalid", env=env)
    _git(repo, "config", "user.name", "Test", env=env)
    # A root commit has no parent, so diff-tree prints nothing for it; every
    # test's interesting commit is the second one.
    (repo / "README.md").write_text("seed\n")
    _git(repo, "add", "README.md", env=env)
    _git(repo, "commit", "-qm", "seed", env=env)
    return repo


def _git(repo, *args, env):
    return subprocess.run(["git", *args], cwd=str(repo), env=env,
                          capture_output=True, text=True)


def _env(tmp_path, *, bin_path=None, config=True, db=True):
    """A hermetic environment: HOME points into tmp_path, so the log, the config
    and the default DB path can none of them reach the operator's real ones."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items()
           if k not in ("A2A_CLI_REGISTRY_BIN", "A2A_AUTODISCOVER_CONFIG",
                        "REGISTRY_DB")}
    env["HOME"] = str(home)
    # PATH without the stub: the hook must find <bin> via the env var only, so a
    # test that omits it exercises the not-found branch.
    if bin_path is not None:
        env["A2A_CLI_REGISTRY_BIN"] = str(bin_path)
    cfg = home / ".config" / "a2a-cli-registry" / "autodiscover.toml"
    if config:
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text('[autodiscover]\nprojects_root = "~/projects"\n')
    dbp = home / ".hermes" / "cli-registry.db"
    if db:
        dbp.parent.mkdir(parents=True, exist_ok=True)
        sqlite3.connect(dbp).close()
    return env, cfg, dbp


def _commit(repo, env, *, add=(), delete=(), message="change"):
    for rel, text in add:
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        _git(repo, "add", rel, env=env)
    for rel in delete:
        _git(repo, "rm", "-q", rel, env=env)
    return _git(repo, "commit", "-qm", message, env=env)


def _wait_for(path: Path, seconds=15.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if path.exists() and path.stat().st_size:
            return True
        time.sleep(0.05)
    return False


# --------------------------------------------------------------------------
# AC-01: the hook starts autodiscover and writes no registry itself
# --------------------------------------------------------------------------

def test_added_script_starts_detached_autodiscover_with_exact_argv(tmp_path):
    env, cfg, dbp = _env(tmp_path)
    stub, argv_file, done = _stub(tmp_path)
    env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    repo = _scratch_repo(tmp_path, env)

    res = _commit(repo, env, add=[("scripts/new_cli.py", "import argparse\n")])

    assert res.returncode == 0
    assert _wait_for(argv_file), "autodiscover was never started"
    assert argv_file.read_text().splitlines() == EXPECTED_ARGV + [
        "--config", str(cfg), "--db", str(dbp)]
    # The commit returned before the 10 s stub finished: it did not wait.
    assert not done.exists()
    assert STARTED in res.stderr


def test_deleted_script_fires_too(tmp_path):
    """--diff-filter=AD: a removed CLI must reach the job as well, or the retire
    breaker never learns the file is gone."""
    env, _, _ = _env(tmp_path)
    stub, argv_file, _ = _stub(tmp_path)
    env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    repo = _scratch_repo(tmp_path, env)
    _commit(repo, env, add=[("scripts/doomed.py", "import argparse\n")])
    argv_file.unlink(missing_ok=True)

    res = _commit(repo, env, delete=["scripts/doomed.py"], message="remove")

    assert res.returncode == 0
    assert _wait_for(argv_file)
    assert STARTED in res.stderr


def test_rename_fires_once_for_both_sides(tmp_path):
    """Without -M, diff-tree reports a rename as one D and one A. Both match, and
    the hook still starts exactly one run."""
    env, _, _ = _env(tmp_path)
    stub, argv_file, _ = _stub(tmp_path, body="")
    env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    repo = _scratch_repo(tmp_path, env)
    _commit(repo, env, add=[("scripts/old_name.py", "import argparse\n")])
    argv_file.unlink(missing_ok=True)

    _git(repo, "mv", "scripts/old_name.py", "scripts/new_name.py", env=env)
    res = _git(repo, "commit", "-qm", "rename", env=env)

    assert res.returncode == 0
    assert _wait_for(argv_file)
    assert res.stderr.count(STARTED) == 1


def test_docs_only_commit_starts_nothing(tmp_path):
    env, _, _ = _env(tmp_path)
    stub, argv_file, _ = _stub(tmp_path)
    env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    repo = _scratch_repo(tmp_path, env)

    res = _commit(repo, env, add=[("docs/note.md", "text\n")])

    assert res.returncode == 0
    assert not argv_file.exists()
    assert "cli autodiscover" not in res.stderr


def test_modified_script_does_not_fire(tmp_path):
    """AD only: editing an already-known CLI is the metadata-refresh path of
    US-CLIREG-AUTODISCOVER-05, not a proposal."""
    env, _, _ = _env(tmp_path)
    stub, argv_file, _ = _stub(tmp_path, body="")
    env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    repo = _scratch_repo(tmp_path, env)
    _commit(repo, env, add=[("scripts/known.py", "import argparse\n")])
    assert _wait_for(argv_file)
    argv_file.unlink()

    res = _commit(repo, env, add=[("scripts/known.py", "import argparse  # edit\n")],
                  message="edit")

    assert res.returncode == 0
    assert not argv_file.exists()


def test_nested_and_non_python_paths_do_not_fire(tmp_path):
    env, _, _ = _env(tmp_path)
    stub, argv_file, _ = _stub(tmp_path)
    env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    repo = _scratch_repo(tmp_path, env)

    res = _commit(repo, env, add=[("scripts/lib/helper.py", "x = 1\n"),
                                  ("scripts/tool.sh", "echo\n")])

    assert res.returncode == 0
    assert not argv_file.exists()


def test_no_commit_text_reaches_the_argv(tmp_path):
    """Ingress: a path is attacker-shaped only if it becomes an argument. It
    never does -- the argv is fixed."""
    env, cfg, dbp = _env(tmp_path)
    stub, argv_file, _ = _stub(tmp_path, body="")
    env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    repo = _scratch_repo(tmp_path, env)

    _commit(repo, env, add=[("scripts/--version; rm -rf x.py", "import argparse\n")])

    assert _wait_for(argv_file)
    argv = argv_file.read_text().splitlines()
    assert argv == EXPECTED_ARGV + ["--config", str(cfg), "--db", str(dbp)]
    assert not any("rm -rf" in a for a in argv)


def test_stub_failure_lands_in_the_post_commit_log(tmp_path):
    """stdout/stderr go to the log, not the inherited descriptors, so an argument
    error of the detached run leaves a trace instead of vanishing."""
    env, _, _ = _env(tmp_path)
    stub, argv_file, _ = _stub(
        tmp_path, body="sys.stderr.write('boom\\n')\nsys.exit(2)\n")
    env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    repo = _scratch_repo(tmp_path, env)

    res = _commit(repo, env, add=[("scripts/new_cli.py", "import argparse\n")])

    log = Path(env["HOME"]) / ".local" / "state" / "a2a-cli-registry" / "post-commit.log"
    assert _wait_for(log), "nothing was written to post-commit.log"
    assert "boom" in log.read_text()
    # The committer's own stderr carries only the started line.
    assert "boom" not in res.stderr


@pytest.mark.parametrize("broken, fragment", [
    ("bin-missing", "no a2a-cli-registry on PATH"),
    ("bin-not-executable", "not an executable file"),
    ("config-missing", "config not found"),
    ("db-missing", "registry db not found"),
])
def test_unavailable_store_skips_with_a_named_reason(tmp_path, broken, fragment):
    env, cfg, dbp = _env(tmp_path, config=(broken != "config-missing"),
                         db=(broken != "db-missing"))
    stub, argv_file, _ = _stub(tmp_path)
    if broken == "bin-not-executable":
        stub.chmod(0o644)
        env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    elif broken != "bin-missing":
        env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    else:
        # The inherited PATH may hold a real a2a-cli-registry (another venv's bin on the
        # host): drop those dirs, or `command -v` finds it and the hook starts.
        env["PATH"] = os.pathsep.join(
            d for d in env["PATH"].split(os.pathsep)
            if not os.access(os.path.join(d, "a2a-cli-registry"), os.X_OK))
    repo = _scratch_repo(tmp_path, env)

    res = _commit(repo, env, add=[("scripts/new_cli.py", "import argparse\n")])

    assert res.returncode == 0
    assert "post-commit: cli autodiscover skipped:" in res.stderr
    assert fragment in res.stderr
    assert STARTED not in res.stderr
    assert not argv_file.exists()
    if broken == "db-missing":
        # The hook never creates a DB: an empty one would be served as an empty
        # catalog by :9113.
        assert not dbp.exists()


def test_bin_missing_resolves_through_path(tmp_path):
    """With no override, <bin> is `command -v a2a-cli-registry`. A stub on PATH
    under that name must be found."""
    env, cfg, dbp = _env(tmp_path)
    stub, argv_file, _ = _stub(tmp_path, body="")
    env["PATH"] = f"{tmp_path}{os.pathsep}{env['PATH']}"
    repo = _scratch_repo(tmp_path, env)

    res = _commit(repo, env, add=[("scripts/new_cli.py", "import argparse\n")])

    assert res.returncode == 0
    assert _wait_for(argv_file)
    assert STARTED in res.stderr


def _executable_code() -> str:
    """Both shipped files with prose removed: Python docstrings and shell
    comments. The ACs forbid section 2 from CALLING register_cli, not from
    naming it -- the step's docstring has to explain what it replaced, and a
    plain substring test over the raw file cannot tell those apart."""
    tree = ast.parse(STEP.read_text())
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                             ast.AsyncFunctionDef)):
            doc = node.body[0] if node.body else None
            if (isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant)
                    and isinstance(doc.value.value, str)):
                doc.value.value = ""
    shell = "\n".join(line for line in HOOK.read_text().splitlines()
                      if not line.lstrip().startswith("#"))
    return ast.unparse(tree) + "\n" + shell


def test_section_two_calls_no_register_cli_and_writes_no_table():
    """AC-01's central claim, pinned structurally: the shipped step calls
    neither register_cli nor any writer of cli / cli_proposal."""
    code = _executable_code()
    assert "register_cli" not in code
    assert "sqlite3" not in code
    for forbidden in ("INSERT INTO", "UPDATE ", "cli_proposal"):
        assert forbidden not in code, f"section 2 must not write: {forbidden}"


def test_hook_is_executable_and_reads_the_committing_checkout():
    """core.hooksPath gives no diagnostic for a non-executable hook: the commit
    just succeeds quietly, which reads exactly like 'fired and skipped'."""
    assert os.access(HOOK, os.X_OK), "githooks/cli-autodiscover-post-commit is not +x"
    code = _executable_code()
    # No `git -C <root>`: the paths must come from the checkout that committed,
    # not from whichever checkout the hook file happens to live in.
    assert "-C" not in code, "section 2 must not pin git to a fixed root"
    assert "--diff-filter=AD" in code
    assert "-M" not in code, "-M would collapse a rename and hide one side"


# --------------------------------------------------------------------------
# AC-02: registrations made before this change are not touched
# --------------------------------------------------------------------------

MANUAL_COLUMNS = "slug, path, enabled, source_class, description, launch_spec"


def _manual_rows(db: Path):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute(
            f"SELECT {MANUAL_COLUMNS} FROM cli "
            "WHERE source_class='manual-register' ORDER BY slug").fetchall()
    finally:
        con.close()


def _copy_live_db(dest: Path) -> None:
    """Snapshot the live registry through sqlite's backup API. The live DB runs
    in WAL mode, so a plain file copy can miss committed pages still in -wal."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True)
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def test_hook_path_leaves_a_live_db_copy_byte_identical(tmp_path):
    """A copy of the real registry, carried through a firing commit: the hook
    writes nothing, so every manual-register row survives byte for byte."""
    if not LIVE_DB.exists():
        pytest.skip(f"no live registry at {LIVE_DB}")
    env, _, _ = _env(tmp_path, db=False)
    dbp = Path(env["HOME"]) / ".hermes" / "cli-registry.db"
    _copy_live_db(dbp)
    before_bytes = dbp.read_bytes()
    before_rows = _manual_rows(dbp)
    assert before_rows, "fixture precondition: the copy has manual-register rows"

    stub, argv_file, _ = _stub(tmp_path, body="")
    env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    repo = _scratch_repo(tmp_path, env)
    res = _commit(repo, env, add=[("scripts/new_cli.py", "import argparse\n")])

    assert res.returncode == 0
    assert _wait_for(argv_file), "the run was never started"
    assert dbp.read_bytes() == before_bytes
    assert _manual_rows(dbp) == before_rows


def test_manual_register_rows_are_not_disabled_or_converted(tmp_path):
    """The same guarantee on a synthetic DB, so it holds on a machine with no
    live registry: a manual-register row keeps enabled, source_class and
    description, and no cli_proposal table appears."""
    env, _, _ = _env(tmp_path, db=False)
    dbp = Path(env["HOME"]) / ".hermes" / "cli-registry.db"
    dbp.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(dbp)
    con.execute("CREATE TABLE cli (slug TEXT PRIMARY KEY, path TEXT, "
                "enabled INT, source_class TEXT, description TEXT, launch_spec TEXT)")
    con.executemany(
        "INSERT INTO cli VALUES (?, ?, 1, 'manual-register', ?, ?)",
        [("backlog_add", "/Users/x/projects/00_Governance/scripts/backlog_add.py",
          "adds a story", "python {path}"),
         ("kp_integrity", "/Users/x/projects/00_Governance/scripts/kp_integrity.py",
          "renumbers KP collisions", "python {path}")])
    con.commit()
    con.close()
    before = _manual_rows(dbp)

    stub, argv_file, _ = _stub(tmp_path, body="")
    env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    repo = _scratch_repo(tmp_path, env)
    # The same slug the hook's own commit introduces: even then nothing is
    # written, because the hook only proposes via the job.
    res = _commit(repo, env, add=[("scripts/backlog_add.py", "import argparse\n")])

    assert res.returncode == 0
    assert _wait_for(argv_file)
    assert _manual_rows(dbp) == before
    tables = sqlite3.connect(dbp).execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    assert ("cli_proposal",) not in tables


def test_live_manual_register_inventory_is_readable():
    """The population AC-02 protects. Asserts shape, not the story's 2026-11-09
    counts (228 / 153 under 00_Governance/scripts today) -- the counts move with
    every hand registration, the invariant does not."""
    if not LIVE_DB.exists():
        pytest.skip(f"no live registry at {LIVE_DB}")
    rows = _manual_rows(LIVE_DB)
    assert rows, "expected manual-register rows to protect"
    assert all(r[3] == "manual-register" for r in rows)


REAL_BIN_TEMPLATE = """\
#!{python}
import os, sys
# The hook starts <bin> with cwd=$HOME; run THIS checkout's code regardless.
sys.path.insert(0, {repo!r})
from core.cli.main import main
raise SystemExit(main(sys.argv[1:]))
"""


def test_first_real_run_dedups_manual_rows_as_already_registered(tmp_path):
    """AC-02 end to end: a firing commit starts the REAL autodiscover through the
    hook, against a copy of the live registry and the live governance checkout.
    Every manual-register row is left byte-identical; each one under
    00_Governance/scripts/ whose file exists and that the scan detects is in
    `skipped` as `already_registered`; rows outside the project do not appear."""
    projects_root = Path("~/projects").expanduser()
    registry_md = projects_root / "00_Governance" / "PROJECT_REGISTRY.md"
    if not LIVE_DB.exists() or not registry_md.exists():
        pytest.skip("needs the live registry and the governance checkout")
    from core.autodiscover.scan import scan_project

    env, cfg, _ = _env(tmp_path, db=False)
    home = Path(env["HOME"])
    dbp = home / ".hermes" / "cli-registry.db"
    _copy_live_db(dbp)
    # Absolute paths: HOME is redirected, so `~` would point into tmp_path.
    cfg.write_text(f'[autodiscover]\nproject_registry = "{registry_md}"\n'
                   f'projects_root = "{projects_root}"\n')
    before = _manual_rows(dbp)
    assert before, "fixture precondition: the copy has manual-register rows"

    real_bin = tmp_path / "a2a-cli-registry"
    real_bin.write_text(REAL_BIN_TEMPLATE.format(python=sys.executable,
                                                 repo=str(REPO)))
    real_bin.chmod(0o755)
    env["A2A_CLI_REGISTRY_BIN"] = str(real_bin)
    repo = _scratch_repo(tmp_path, env)
    res = _commit(repo, env, add=[("scripts/new_cli.py", "import argparse\n")])
    assert res.returncode == 0, res.stderr
    assert STARTED in res.stderr

    # The audit record lands under the redirected HOME, never in the operator's.
    runs = home / ".local" / "state" / "a2a-cli-registry" / "discovery-runs.jsonl"
    log = home / ".local" / "state" / "a2a-cli-registry" / "post-commit.log"
    assert _wait_for(runs, seconds=90), (
        "the detached run left no audit record; post-commit.log:\n"
        + (log.read_text() if log.exists() else "<absent>"))
    record = json.loads(runs.read_text().splitlines()[-1])
    assert record["outcome"] == "ok", record
    assert record["trigger"] == "post-commit"
    assert record["projects_scanned"] == ["00_Governance"]

    after = _manual_rows(dbp)
    assert after == before, "a manual-register row was modified or removed"

    already = {s["cli_identity_or_project"] for s in record["skipped"]
               if s["reason"] == "already_registered"}
    scan = scan_project("00_Governance", str(projects_root))
    identities_by_path: dict[str, set[str]] = {}
    for d in scan.detected:
        identities_by_path.setdefault(os.path.realpath(d.path), set()).add(d.cli_identity)

    gov = [r for r in before if r[1] and "/00_Governance/scripts/" in r[1]]
    detected = [r for r in gov
                if os.path.isfile(r[1]) and os.path.realpath(r[1]) in identities_by_path]
    assert detected, "fixture precondition: some governance manual rows are detected"
    missing = [r[0] for r in detected
               if not identities_by_path[os.path.realpath(r[1])] <= already]
    assert not missing, f"not reported already_registered: {missing}"

    # Rows outside the scanned project do not appear.
    assert all(i.startswith("00_Governance:") for i in already)
    reported_paths = {p for p, ids in identities_by_path.items() if ids & already}
    outside = [r[0] for r in before if r not in gov and r[1]
               and os.path.realpath(r[1]) in reported_paths]
    assert not outside, f"rows outside 00_Governance/scripts reported: {outside}"


# --------------------------------------------------------------------------
# The documented splice is the one that works
# --------------------------------------------------------------------------

DOC = REPO / "docs" / "autodiscover-post-commit.md"


def _documented_section_two() -> str:
    """The bash block the operator is told to paste into the governance hook.

    Extracted rather than copied: a doc that drifts from the shipped hook is how
    an operator ends up with a section 2 that silently never fires.
    """
    blocks, current, inside = [], [], False
    for line in DOC.read_text().splitlines():
        if line.startswith("```bash"):
            inside, current = True, []
            continue
        if inside and line.startswith("```"):
            blocks.append("\n".join(current))
            inside = False
            continue
        if inside:
            current.append(line)
    section = [b for b in blocks if "--- 2." in b]
    assert len(section) == 1, "docs must carry exactly one section-2 splice block"
    return section[0]


def test_documented_splice_starts_the_shipped_hook(tmp_path):
    """Governance's hook as the operator would leave it after the splice:
    `set -euo pipefail`, the documented block, exit 0."""
    env, cfg, dbp = _env(tmp_path)
    stub, argv_file, _ = _stub(tmp_path, body="")
    env["A2A_CLI_REGISTRY_BIN"] = str(stub)
    env["A2A_CLI_REGISTRY_REPO"] = str(REPO)

    hooks = tmp_path / "spliced-hooks"
    hooks.mkdir()
    hook = hooks / "post-commit"
    hook.write_text("#!/usr/bin/env bash\nset -euo pipefail\n\n"
                    + _documented_section_two() + "\n\nexit 0\n")
    hook.chmod(0o755)

    repo = tmp_path / "spliced"
    (repo / "scripts").mkdir(parents=True)
    _git(repo, "init", "-q", env=env)
    _git(repo, "config", "core.hooksPath", str(hooks), env=env)
    _git(repo, "config", "user.email", "test@example.invalid", env=env)
    _git(repo, "config", "user.name", "Test", env=env)
    (repo / "README.md").write_text("seed\n")
    _git(repo, "add", "README.md", env=env)
    _git(repo, "commit", "-qm", "seed", env=env)

    res = _commit(repo, env, add=[("scripts/new_cli.py", "import argparse\n")])

    assert res.returncode == 0, res.stderr
    assert _wait_for(argv_file), f"the spliced hook started nothing: {res.stderr}"
    assert argv_file.read_text().splitlines() == EXPECTED_ARGV + [
        "--config", str(cfg), "--db", str(dbp)]
    assert STARTED in res.stderr


def test_documented_splice_survives_a_missing_registry_checkout(tmp_path):
    """The splice adds a cross-repo dependency: governance's hook calls a file in
    this checkout. If it is gone, the commit must still land, with a reason."""
    env, _, _ = _env(tmp_path)
    env["A2A_CLI_REGISTRY_REPO"] = str(tmp_path / "not-a-checkout")

    hooks = tmp_path / "spliced-hooks"
    hooks.mkdir()
    hook = hooks / "post-commit"
    hook.write_text("#!/usr/bin/env bash\nset -euo pipefail\n\n"
                    + _documented_section_two() + "\n\nexit 0\n")
    hook.chmod(0o755)

    repo = tmp_path / "spliced"
    (repo / "scripts").mkdir(parents=True)
    _git(repo, "init", "-q", env=env)
    _git(repo, "config", "core.hooksPath", str(hooks), env=env)
    _git(repo, "config", "user.email", "test@example.invalid", env=env)
    _git(repo, "config", "user.name", "Test", env=env)
    (repo / "README.md").write_text("seed\n")
    _git(repo, "add", "README.md", env=env)
    _git(repo, "commit", "-qm", "seed", env=env)

    res = _commit(repo, env, add=[("scripts/new_cli.py", "import argparse\n")])

    assert res.returncode == 0
    assert "cli autodiscover skipped: step not found" in res.stderr
