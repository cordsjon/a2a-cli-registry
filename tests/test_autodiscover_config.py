"""US-CLIREG-AUTODISCOVER-06: audit records, schema footprint, config ingress.

AC-01 one `kind: "run"` record per run under `<audit-log>.lock`, four-value
      outcome, retention 200-newest OR 90 days, atomic prune.
AC-02 the change adds only `cli_proposal`; a pre-change DB keeps its `cli` rows.
AC-03 projects come from the `[autodiscover]` TOML keys; bad names never scanned.
AC-04 the change set stays inside its declared scope (diff assertion).

Every test runs against a `--db` under `tmp_path`; the live registry is never
opened. The DB, the file locks and the audit log are real, not mocked: they are
the seams these ACs are about.
"""
import ast
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time

import pytest

from core.autodiscover import audit
from core.autodiscover import run as ad_run
from core.autodiscover.config import is_valid_project_name
from core.cli.main import main
from core.store.db import init_db, with_file_lock

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "autodiscover")
PRE_CHANGE_SCHEMA = os.path.join(FIXTURES, "pre_change_cli_schema.sql")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE_DIR = os.path.join(REPO_ROOT, "core", "autodiscover")
STORY = "US-CLIREG-AUTODISCOVER-06"

#: The design note's run-record schema, plus `kind` (AC-01) and `attempts`
#: (the retry count of US-CLIREG-AUTODISCOVER-09).
RUN_RECORD_KEYS = {
    "kind", "run_id", "started_at", "finished_at", "trigger",
    "projects_scanned", "detected", "proposed_new", "updated", "retired",
    "skipped", "errors", "outcome", "attempts",
}
OUTCOMES = {"ok", "partial", "locked", "failed"}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _registry_text(names):
    rows = "".join(f"| `{n}` | fixture | Active |\n" for n in names)
    return ("## Active Projects\n\n| Directory | Purpose | Status |\n"
            "|-----------|---------|--------|\n" + rows)


class Fleet:
    """A writable copy of the fixture projects and a config pointing at it."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.root = tmp_path / "projects"
        shutil.copytree(os.path.join(FIXTURES, "projects"), self.root)
        self.registry = tmp_path / "PROJECT_REGISTRY.md"
        shutil.copy(os.path.join(FIXTURES, "PROJECT_REGISTRY.md"), self.registry)
        self.config = str(tmp_path / "config.toml")
        self.write_config(f'project_registry = "{self.registry}"\n'
                          f'projects_root = "{self.root}"\n')
        self.db = str(tmp_path / "registry.db")
        self.log = str(tmp_path / "runs.jsonl")

    def write_config(self, body):
        with open(self.config, "w", encoding="utf-8") as fh:
            fh.write("[autodiscover]\n" + body)

    def write_registry(self, names):
        self.registry.write_text(_registry_text(names), encoding="utf-8")

    def run(self, *extra):
        return main(["autodiscover", "--now", "--config", self.config,
                     "--db", self.db, "--audit-log", self.log, *extra])

    def runs(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as fh:
            return [r for r in map(json.loads, filter(str.strip, fh))
                    if r["kind"] == "run"]

    def proposal_count(self):
        with sqlite3.connect(self.db) as conn:
            return conn.execute("SELECT COUNT(*) FROM cli_proposal").fetchone()[0]


@pytest.fixture
def fleet(tmp_path):
    return Fleet(tmp_path)


def _sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _assert_schema(record):
    assert set(record) == RUN_RECORD_KEYS
    assert record["kind"] == "run"
    assert record["outcome"] in OUTCOMES
    assert record["trigger"] in ("manual", "scheduled", "post-commit")
    assert isinstance(record["started_at"], float)
    assert isinstance(record["finished_at"], float)
    assert record["finished_at"] >= record["started_at"]
    for d in record["detected"]:
        assert set(d) == {"cli_identity", "project", "path", "command_group"}
    assert all(isinstance(i, str) for i in record["proposed_new"])
    assert all(isinstance(i, str) for i in record["retired"])
    for u in record["updated"]:
        assert set(u) == {"cli_identity", "field", "old", "new"}
    for s in record["skipped"]:
        assert set(s) == {"cli_identity_or_project", "reason"}
    for e in record["errors"]:
        assert {"project", "error_class", "message"} <= set(e)


# --------------------------------------------------------------------------
# AC-01: one run record per run, every outcome
# --------------------------------------------------------------------------

def test_ac01_ok_run_appends_one_record_matching_the_schema(fleet):
    assert fleet.run() == 0
    [record] = fleet.runs()
    _assert_schema(record)
    assert record["outcome"] == "ok"
    assert len(record["detected"]) == 4
    assert {d["project"] for d in record["detected"]} == {
        "fixture-a", "fixture-b", "00_Governance"}
    assert sorted(record["proposed_new"]) == sorted(
        d["cli_identity"] for d in record["detected"])


def test_ac01_zero_detection_run_still_appends_one_record(fleet):
    (fleet.root / "empty-project").mkdir()
    fleet.write_registry(["empty-project"])
    assert fleet.run() == 0
    [record] = fleet.runs()
    _assert_schema(record)
    assert record["outcome"] == "ok"
    assert record["detected"] == [] and record["proposed_new"] == []


def test_ac01_partial_run_appends_one_record_with_the_error(fleet):
    fleet.write_registry(["fixture-a", "not-on-disk"])
    assert fleet.run() == 0
    [record] = fleet.runs()
    _assert_schema(record)
    assert record["outcome"] == "partial"
    assert [e["project"] for e in record["errors"]] == ["not-on-disk"]
    assert {d["project"] for d in record["detected"]} == {"fixture-a"}


def test_ac01_locked_run_writes_its_record_and_leaves_the_db_alone(fleet):
    assert fleet.run() == 0
    before = _sha(fleet.db)
    with with_file_lock(fleet.db + ".lock"):
        assert fleet.run() == 0
    runs = fleet.runs()
    assert len(runs) == 2
    _assert_schema(runs[-1])
    assert runs[-1]["outcome"] == "locked"
    assert _sha(fleet.db) == before


def test_ac01_audit_append_takes_the_audit_log_lock_not_the_db_lock(
        fleet, monkeypatch):
    taken = []
    real = audit.with_file_lock

    def spy(path):
        taken.append(path)
        return real(path)

    monkeypatch.setattr(audit, "with_file_lock", spy)
    # The DB lock is held for the whole run: the record is written anyway,
    # which a shared lock would make impossible (it would block forever).
    with with_file_lock(fleet.db + ".lock"):
        assert fleet.run() == 0
    assert taken == [os.path.expanduser(fleet.log) + ".lock"]
    assert fleet.runs()[-1]["outcome"] == "locked"


def test_ac01_reconcile_raising_rolls_back_and_exits_1(fleet, monkeypatch):
    init_db(fleet.db)
    before = _sha(fleet.db)
    real = ad_run.reconcile

    def reconcile_then_fail(session, *args, **kwargs):
        result = real(session, *args, **kwargs)
        # Non-vacuity: the rows really were pending when the failure hit.
        assert result.proposed_new
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ad_run, "reconcile", reconcile_then_fail)
    assert fleet.run() == 1
    [record] = fleet.runs()
    _assert_schema(record)
    assert record["outcome"] == "failed"
    assert record["errors"] == [{"project": "", "error_class": "OperationalError",
                                 "message": "database is locked"}]
    assert _sha(fleet.db) == before
    assert fleet.proposal_count() == 0


def test_ac01_a_failure_without_a_message_still_writes_its_record(
        fleet, monkeypatch):
    def fail(*_args, **_kwargs):
        raise RuntimeError()

    monkeypatch.setattr(ad_run, "reconcile", fail)
    assert fleet.run() == 1
    [record] = fleet.runs()
    assert record["outcome"] == "failed"
    assert record["errors"][0]["error_class"] == "RuntimeError"
    assert record["errors"][0]["message"] == "RuntimeError"


@pytest.mark.parametrize("registry", ["empty", "missing_file"])
def test_ac01_registry_yielding_no_project_fails_without_opening_the_db(
        fleet, registry):
    if registry == "empty":
        fleet.write_registry([])
        expected_class = "EmptyProjectRegistry"
    else:
        fleet.registry.unlink()
        expected_class = "FileNotFoundError"
    assert fleet.run() == 1
    [record] = fleet.runs()
    _assert_schema(record)
    assert record["outcome"] == "failed"
    assert record["errors"][0]["error_class"] == expected_class
    assert record["errors"][0]["message"]
    assert not os.path.exists(fleet.db)
    assert not os.path.exists(fleet.db + ".lock")


def test_ac01_three_runs_append_exactly_three_records(fleet):
    for _ in range(3):
        assert fleet.run() == 0
    assert len(fleet.runs()) == 3
    assert len({r["run_id"] for r in fleet.runs()}) == 3


def _old_run(started_at, run_id):
    return {"kind": "run", "run_id": run_id, "started_at": started_at,
            "outcome": "ok"}


def _write_records(path, records):
    with open(path, "w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")


def _ids(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line)["run_id"] for line in fh if line.strip()]


def test_ac01_retention_prunes_only_records_outside_both_rules(tmp_path):
    log = str(tmp_path / "runs.jsonl")
    now = time.time()
    expired = [_old_run(now - 100 * 86400, f"old{i}") for i in range(50)]
    recent = [_old_run(now - 86400, f"new{i}") for i in range(200)]
    _write_records(log, expired + recent)
    audit.append_record(log, _old_run(now, "latest"))
    kept = _ids(log)
    # 251 records: the newest 200 are kept by count; the 201st newest
    # (`new0`) is outside the count but inside 90 days, so it stays too; the
    # 50 that are both old and outside the newest 200 go.
    assert len(kept) == 201
    assert kept[0] == "new0" and kept[-1] == "latest"
    assert not any(i.startswith("old") for i in kept)


def test_ac01_retention_keeps_old_records_among_the_newest_200(tmp_path):
    log = str(tmp_path / "runs.jsonl")
    ancient = time.time() - 365 * 86400
    _write_records(log, [_old_run(ancient, f"a{i}") for i in range(205)])
    audit.append_record(log, _old_run(ancient, "a205"))
    kept = _ids(log)
    assert kept == [f"a{i}" for i in range(6, 206)]


def test_ac01_prune_rewrites_atomically_and_only_when_it_drops(
        tmp_path, monkeypatch):
    log = str(tmp_path / "runs.jsonl")
    replaced = []
    real_replace = os.replace

    def spy(src, dst):
        replaced.append((src, dst))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    audit.append_record(log, _old_run(time.time(), "fresh"))
    assert replaced == []                       # nothing expired: plain append

    ancient = time.time() - 365 * 86400
    _write_records(log, [_old_run(ancient, f"a{i}") for i in range(200)])
    audit.append_record(log, _old_run(time.time(), "fresh2"))
    [(src, dst)] = replaced
    assert dst == log
    assert os.path.dirname(src) == os.path.dirname(log)
    assert not os.path.exists(src)
    assert len(_ids(log)) == 200


def _imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module


def _package_trees():
    for name in sorted(os.listdir(PACKAGE_DIR)):
        if name.endswith(".py"):
            with open(os.path.join(PACKAGE_DIR, name), encoding="utf-8") as fh:
                yield name, ast.parse(fh.read())


def test_ac01_package_imports_no_governance_lib():
    offenders = [(name, mod) for name, tree in _package_trees()
                 for mod in _imports(tree)
                 if mod.split(".")[0] in ("lib", "scripts")]
    assert offenders == []


# --------------------------------------------------------------------------
# AC-02: only cli_proposal is added; a pre-change DB keeps its cli rows
# --------------------------------------------------------------------------

_INSERT_CLI = (
    "INSERT INTO cli (slug, lang, launch_spec, description, health_status, "
    "not_standalone, enabled, a2a_invokable) VALUES (?, 'python', '{}', ?, "
    "'healthy', 0, ?, 0)")


def _pre_change_db(path):
    with open(PRE_CHANGE_SCHEMA, encoding="utf-8") as fh:
        ddl = fh.read()
    with sqlite3.connect(path) as conn:
        conn.executescript(ddl)
        conn.executemany(_INSERT_CLI, [("hand-one", "one", 1),
                                       ("hand-two", "two", 1),
                                       ("hand-off", "off", 0)])


def _tables(path):
    with sqlite3.connect(path) as conn:
        return {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}


def _cli_columns(path):
    with sqlite3.connect(path) as conn:
        return conn.execute("PRAGMA table_info(cli)").fetchall()


def test_ac02_pre_change_db_reads_identically_after_a_zero_detection_run(fleet):
    _pre_change_db(fleet.db)
    query = "SELECT slug, enabled FROM cli ORDER BY slug"
    with sqlite3.connect(fleet.db) as conn:
        before = conn.execute(query).fetchall()
    tables_before = _tables(fleet.db)
    columns_before = _cli_columns(fleet.db)
    assert "cli_proposal" not in tables_before

    (fleet.root / "empty-project").mkdir()
    fleet.write_registry(["empty-project"])
    assert fleet.run() == 0
    assert fleet.runs()[-1]["detected"] == []

    with sqlite3.connect(fleet.db) as conn:
        after = conn.execute(query).fetchall()
        enabled = conn.execute(
            "SELECT COUNT(*) FROM cli WHERE enabled = 1").fetchone()[0]
    assert after == before
    assert enabled == 2
    assert _cli_columns(fleet.db) == columns_before
    assert _tables(fleet.db) - tables_before == {"cli_proposal"}
    assert tables_before <= _tables(fleet.db)


def test_ac02_head_schema_is_the_pre_change_schema_plus_cli_proposal(tmp_path):
    fresh = str(tmp_path / "fresh.db")
    init_db(fresh)
    pre = str(tmp_path / "pre.db")
    _pre_change_db(pre)
    assert _cli_columns(fresh) == _cli_columns(pre)
    assert _tables(fresh) == _tables(pre) | {"cli_proposal"}


# --------------------------------------------------------------------------
# AC-03: config ingress
# --------------------------------------------------------------------------

@pytest.mark.parametrize("body, missing", [
    ('projects_root = "/x"\n', "project_registry"),
    ('project_registry = "/x.md"\n', "projects_root"),
    ('project_registry = ""\nprojects_root = "/x"\n', "project_registry"),
    ("", "project_registry, projects_root"),
])
def test_ac03_missing_key_exits_2_before_lock_db_or_audit(
        fleet, capsys, body, missing):
    fleet.write_config(body)
    assert fleet.run() == 2
    err = capsys.readouterr().err.strip()
    assert len(err.splitlines()) == 1
    assert missing in err
    for path in (fleet.db, fleet.db + ".lock", fleet.log, fleet.log + ".lock"):
        assert not os.path.exists(path), path


def test_ac03_tilde_paths_are_expanded(fleet, monkeypatch):
    home = fleet.tmp / "home"
    home.mkdir()
    shutil.move(str(fleet.root), str(home / "projects"))
    shutil.move(str(fleet.registry), str(home / "REG.md"))
    monkeypatch.setenv("HOME", str(home))
    fleet.write_config('project_registry = "~/REG.md"\n'
                       'projects_root = "~/projects"\n')
    assert fleet.run() == 0
    [record] = fleet.runs()
    assert record["outcome"] == "ok"
    assert len(record["detected"]) == 4
    assert all(d["path"].startswith(str(home / "projects"))
               for d in record["detected"])


def test_ac03_only_the_active_projects_table_is_read(fleet):
    (fleet.root / "fixture-unlisted").mkdir()
    assert fleet.run() == 0
    [record] = fleet.runs()
    assert record["projects_scanned"] == ["fixture-a", "fixture-b", "00_Governance"]


def test_ac03_dotdot_row_is_skipped_and_nothing_outside_the_root_is_read(
        fleet, monkeypatch):
    outside = fleet.tmp / "outside" / "scripts"
    outside.mkdir(parents=True)
    shutil.copy(fleet.root / "fixture-b" / "scripts" / "gamma_cli.py",
                outside / "evil_cli.py")
    scanned = []
    real = ad_run.scan_project

    def spy(name, root):
        scanned.append(name)
        return real(name, root)

    monkeypatch.setattr(ad_run, "scan_project", spy)
    assert fleet.run() == 0
    [record] = fleet.runs()
    assert "../outside" not in scanned
    assert {"cli_identity_or_project": "../outside",
            "reason": "invalid_project_name"} in record["skipped"]
    assert "../outside" not in record["projects_scanned"]
    with sqlite3.connect(fleet.db) as conn:
        paths = [r[0] for r in conn.execute("SELECT path FROM cli_proposal")]
    assert paths and not any("evil_cli" in p or "outside" in p for p in paths)


@pytest.mark.parametrize("name", [
    "", ".", "..", "../outside", "a/b", "a\\b", "/etc", "fixture-a/"])
def test_ac03_name_that_is_not_one_path_component_is_invalid(name):
    assert not is_valid_project_name(name)


@pytest.mark.parametrize("name", ["fixture-a", "00_Governance", "a.b"])
def test_ac03_single_component_name_is_valid(name):
    assert is_valid_project_name(name)


def _docstring_nodes(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)) and node.body:
            first = node.body[0]
            if (isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                yield first.value


def test_ac03_package_hardcodes_no_governance_path():
    """String constants, docstrings excluded: a grep cannot tell a hardcoded
    path from prose that names the project."""
    offenders = []
    for name, tree in _package_trees():
        docstrings = {id(n) for n in _docstring_nodes(tree)}
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and id(node) not in docstrings
                    and ("00_Governance" in node.value
                         or "PROJECT_REGISTRY" in node.value)):
                offenders.append((name, node.lineno, node.value))
    assert offenders == []


# --------------------------------------------------------------------------
# AC-04: the change set stays inside its declared scope
# --------------------------------------------------------------------------

def _git(cwd, *args):
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True,
                          text=True, check=True).stdout


def _story_paths(cwd, *pathspec):
    """Every path a commit tagged with this story touched, on HEAD's history."""
    out = _git(cwd, "log", "HEAD", f"--grep={STORY}", "--fixed-strings",
               "--name-only", "--format=", "--", *pathspec)
    return {line for line in out.splitlines() if line.strip()}


def _is_git_checkout(path):
    return subprocess.run(["git", "-C", path, "rev-parse", "--git-dir"],
                          capture_output=True).returncode == 0


#: Paths the plane runner refuses in a diff, plus files AC-04 names.
_FORBIDDEN_IN_REPO = (".claude/", "dags/", ".venv", "BACKLOG.md",
                      "scripts/plane_runner.py", "scripts/backlog_add.py",
                      "roadmap/plane.yaml", "roadmap/projects.yaml")


def test_ac04_registry_change_set_stays_in_scope():
    if not _is_git_checkout(REPO_ROOT):
        pytest.skip("not a git checkout (git-archive export): no diff to assert")
    paths = _story_paths(REPO_ROOT)
    assert paths, f"no commit on HEAD carries {STORY}: the assertion would be vacuous"
    offenders = sorted(p for p in paths
                       if p.startswith(_FORBIDDEN_IN_REPO)
                       or os.path.basename(p) == "register_cli.py")
    assert offenders == []


def test_ac04_no_out_of_scope_repo_is_touched_by_this_story():
    governance = os.path.expanduser("~/projects/00_Governance")
    checked = 0
    if _is_git_checkout(governance):
        checked += 1
        # BACKLOG.md carries the plane runner's own state edits for the story
        # (block, retry, comment), not the change set.
        paths = _story_paths(governance) - {"BACKLOG.md"}
        allowed_tests = {p for p in paths if p.startswith("tests/")}
        assert paths - allowed_tests <= {"githooks/post-commit"}
        assert len(allowed_tests) <= 1
    for untouched in ("~/.hermes/hermes-adapter", "~/.hermes/plugins/a2a"):
        path = os.path.expanduser(untouched)
        # Each is checked from its own directory: the adapter is its own repo,
        # the plugin lives inside ~/.hermes's; "." scopes the log to the path.
        if os.path.isdir(path) and _is_git_checkout(path):
            checked += 1
            assert _story_paths(path, ".") == set(), untouched
    if not checked:
        pytest.skip("neither 00_Governance nor ~/.hermes is checked out here")
