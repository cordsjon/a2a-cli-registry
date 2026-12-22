"""US-CLIREG-AUTODISCOVER-05: what one autodiscover RUN does.

AC-01 metadata and content updates, AC-02 the three trigger paths,
AC-03 partial failure isolation, AC-04 scan-without-the-lock concurrency.

Every test runs against a `--db` and an `--audit-log` under `tmp_path`, and
builds its own project tree there. The live registry at
`~/.hermes/cli-registry.db` and the real `~/projects` are never touched: a
scan that walked the real tree would propose the operator's whole fleet into
a test DB, and a chmod'd fixture would be a real file.
"""
import hashlib
import json
import os
import shlex
import textwrap

import portalocker
import pytest
from sqlmodel import select

from core.autodiscover import run as ad_run
from core.autodiscover.run import _db_lock_path
from core.cli import main as cli_main
from core.cli.main import main
from core.models import Cli, CliProposal
from core.store.db import get_session, init_db

# --------------------------------------------------------------------------
# fixture sources
#
# Written as text rather than committed as fixture files so a test can edit
# one and rescan: AC-01 is entirely about the second run seeing a change.
# --------------------------------------------------------------------------

ALPHA_V1 = '''\
"""Alpha module docstring."""
import typer

app = typer.Typer(help="alpha help v1")


@app.command()
def one():
    """One."""


if __name__ == "__main__":
    app()
'''

#: Same identity (path + command group `app`), changed help text and a second
#: subcommand. The hash changes too, so one edit exercises all three fields.
ALPHA_V2 = '''\
"""Alpha module docstring."""
import typer

app = typer.Typer(help="alpha help v2")


@app.command()
def one():
    """One."""


@app.command()
def two():
    """Two."""


if __name__ == "__main__":
    app()
'''


def _argparse_source(description: str, subcommand: str) -> str:
    return textwrap.dedent(f'''\
        """Module docstring."""
        import argparse


        def main():
            parser = argparse.ArgumentParser(description="{description}")
            sub = parser.add_subparsers(dest="cmd")
            sub.add_parser("{subcommand}")
            return parser.parse_args()


        if __name__ == "__main__":
            main()
        ''')


ALPHA_IDENTITY = "fixture-a:scripts/alpha_cli.py:app"
BETA_IDENTITY = "fixture-a:scripts/beta_cli.py:__main__"
GAMMA_IDENTITY = "fixture-b:scripts/gamma_cli.py:__main__"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _sha(path) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


class Fleet:
    """A project tree, a project registry, a config and a run command."""

    def __init__(self, tmp_path, projects):
        self.tmp_path = tmp_path
        self.root = tmp_path / "projects"
        for project, files in projects.items():
            for relpath, source in files.items():
                target = self.root / project / relpath
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(source, encoding="utf-8")
        self.registry = tmp_path / "PROJECT_REGISTRY.md"
        self.write_registry(sorted(projects))
        self.config = str(tmp_path / "config.toml")
        (tmp_path / "config.toml").write_text(
            "[autodiscover]\n"
            f'project_registry = "{self.registry}"\n'
            f'projects_root = "{self.root}"\n',
            encoding="utf-8")
        self.db = str(tmp_path / "registry.db")
        self.log = str(tmp_path / "runs.jsonl")

    def write_registry(self, names):
        rows = "".join(f"| `{name}` | purpose |\n" for name in names)
        self.registry.write_text(
            "# Projects\n\n## Active Projects\n\n"
            "| Directory | Purpose |\n| --- | --- |\n" + rows
            + "\n## Archived\n\n| Directory | Purpose |\n| --- | --- |\n",
            encoding="utf-8")

    def path(self, project, relpath):
        return self.root / project / relpath

    def run(self, *extra):
        return main(["autodiscover", "--now", "--config", self.config,
                     "--db", self.db, "--audit-log", self.log, *extra])

    def approve(self, cli_identity, *extra):
        return main(["proposals", "--approve", cli_identity, "--config",
                     self.config, "--db", self.db, "--audit-log", self.log,
                     *extra])

    def records(self):
        with open(self.log, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def runs(self):
        return [r for r in self.records() if r["kind"] == "run"]

    def last_run(self):
        return self.runs()[-1]

    def session(self):
        return get_session(init_db(self.db))

    def proposal(self, cli_identity):
        with self.session() as session:
            return session.get(CliProposal, cli_identity)

    def proposals(self):
        with self.session() as session:
            return {p.cli_identity: p
                    for p in session.exec(select(CliProposal)).all()}


@pytest.fixture
def fleet(tmp_path):
    """Two healthy projects: a typer CLI, and one argparse CLI each."""
    return Fleet(tmp_path, {
        "fixture-a": {
            "scripts/alpha_cli.py": ALPHA_V1,
            "scripts/beta_cli.py": _argparse_source("beta help v1", "list"),
        },
        "fixture-b": {
            "scripts/gamma_cli.py": _argparse_source("gamma help v1", "show"),
        },
    })


def _updates_for(record, cli_identity):
    return {u["field"]: u for u in record["updated"]
            if u["cli_identity"] == cli_identity}


# ==========================================================================
# AC-01: metadata and content updates
# ==========================================================================

def test_changed_metadata_refreshes_a_proposed_entry_in_place(fleet):
    """Help text and subcommand list changed -> same row, still proposed, and
    one `updated` entry per changed field carrying old and new."""
    assert fleet.run() == 0
    before = fleet.proposal(ALPHA_IDENTITY)
    assert before.state == "proposed"
    assert before.help_text == "alpha help v1"
    assert json.loads(before.subcommands) == ["one"]
    first_seen = before.first_seen_at

    fleet.path("fixture-a", "scripts/alpha_cli.py").write_text(
        ALPHA_V2, encoding="utf-8")
    assert fleet.run() == 0

    after = fleet.proposal(ALPHA_IDENTITY)
    assert after.state == "proposed"
    assert after.help_text == "alpha help v2"
    assert json.loads(after.subcommands) == ["one", "two"]
    # Refreshed IN PLACE: one row for this identity, and the same row (its
    # first_seen_at is the original one, so it was not re-inserted).
    assert after.first_seen_at == first_seen
    assert sum(1 for i in fleet.proposals() if i == ALPHA_IDENTITY) == 1
    assert fleet.last_run()["proposed_new"] == []

    updates = _updates_for(fleet.last_run(), ALPHA_IDENTITY)
    assert updates["help_text"]["old"] == "alpha help v1"
    assert updates["help_text"]["new"] == "alpha help v2"
    assert json.loads(updates["subcommands"]["old"]) == ["one"]
    assert json.loads(updates["subcommands"]["new"]) == ["one", "two"]
    assert updates["content_sha256"]["new"] == _sha(
        fleet.path("fixture-a", "scripts/alpha_cli.py"))
    # Every record carries exactly the four AC keys, nothing else.
    for update in fleet.last_run()["updated"]:
        assert set(update) == {"cli_identity", "field", "old", "new"}


def test_an_unchanged_tree_reports_no_update(fleet):
    """The control for the test above: without an edit there is no `updated`
    entry at all, so a refresh means a real change."""
    assert fleet.run() == 0
    assert fleet.run() == 0
    assert fleet.last_run()["updated"] == []
    assert fleet.last_run()["proposed_new"] == []


def test_an_active_entry_records_only_its_content_hash(fleet):
    """An approved entry whose file changed: `content_sha256` in `updated`,
    nothing else -- not its help text, not its subcommands, not its `cli` row.

    Approval binds to the identity, not to the content, so an edit to an
    approved file stays live without re-review.
    """
    assert fleet.run() == 0
    assert fleet.approve(ALPHA_IDENTITY) == 0
    before = fleet.proposal(ALPHA_IDENTITY)
    assert before.state == "active"
    old_sha = before.content_sha256
    with fleet.session() as session:
        row_before = session.get(Cli, "alpha_cli")
        cli_before = (row_before.slug, row_before.path, row_before.enabled,
                      row_before.description, row_before.launch_spec,
                      row_before.source_class)

    fleet.path("fixture-a", "scripts/alpha_cli.py").write_text(
        ALPHA_V2, encoding="utf-8")
    assert fleet.run() == 0

    updates = _updates_for(fleet.last_run(), ALPHA_IDENTITY)
    assert list(updates) == ["content_sha256"]
    assert updates["content_sha256"]["old"] == old_sha
    assert updates["content_sha256"]["new"] == _sha(
        fleet.path("fixture-a", "scripts/alpha_cli.py"))

    after = fleet.proposal(ALPHA_IDENTITY)
    assert after.state == "active"
    assert after.help_text == "alpha help v1"          # not rewritten
    assert json.loads(after.subcommands) == ["one"]    # not rewritten
    assert after.content_sha256 == updates["content_sha256"]["new"]
    with fleet.session() as session:
        row_after = session.get(Cli, "alpha_cli")
        assert (row_after.slug, row_after.path, row_after.enabled,
                row_after.description, row_after.launch_spec,
                row_after.source_class) == cli_before
    assert fleet.last_run()["retired"] == []


def test_an_active_entrys_content_change_is_reported_once(fleet):
    """The stored hash is what stops the second run re-reporting the same
    edit: one edit, one `updated` entry, then silence."""
    assert fleet.run() == 0
    assert fleet.approve(ALPHA_IDENTITY) == 0
    fleet.path("fixture-a", "scripts/alpha_cli.py").write_text(
        ALPHA_V2, encoding="utf-8")

    assert fleet.run() == 0
    assert len(_updates_for(fleet.last_run(), ALPHA_IDENTITY)) == 1
    assert fleet.run() == 0
    assert _updates_for(fleet.last_run(), ALPHA_IDENTITY) == {}
    assert fleet.proposal(ALPHA_IDENTITY).state == "active"


# ==========================================================================
# AC-02: the trigger paths
# ==========================================================================

def test_the_three_triggers_run_one_code_path_and_are_named_in_the_record(
        fleet, monkeypatch):
    """Default, --trigger post-commit and --scheduled reach `run_from_args`
    with argument sets that differ only in the trigger, and each writes a run
    record naming it.

    The spy delegates to the real function, so the runs below really ran.
    """
    seen = []
    real = ad_run.run_from_args

    def spy(args, **kwargs):
        seen.append({k: v for k, v in vars(args).items()
                     if k in ("command", "now", "project", "trigger",
                              "scheduled", "retry_locked", "allow_mass_retire",
                              "db", "config", "audit_log")})
        return real(args, **kwargs)

    monkeypatch.setattr(ad_run, "run_from_args", spy)

    assert fleet.run() == 0
    assert fleet.run("--trigger", "post-commit") == 0
    assert fleet.run("--scheduled") == 0

    assert [r["trigger"] for r in fleet.runs()] == [
        "manual", "post-commit", "scheduled"]
    # One code path: the three argument sets differ in `trigger`/`scheduled`
    # and in nothing else.
    assert [s.pop("trigger") for s in seen] == [
        "manual", "post-commit", "scheduled"]
    assert [s.pop("scheduled") for s in seen] == [False, False, True]
    assert seen[0] == seen[1] == seen[2]
    # ...and all three really ran: same projects, same outcome, no new
    # proposals after the first (the tree never changed).
    outcomes = [(r["outcome"], r["projects_scanned"]) for r in fleet.runs()]
    assert outcomes == [("ok", ["fixture-a", "fixture-b"])] * 3
    assert [len(r["proposed_new"]) for r in fleet.runs()] == [3, 0, 0]


def test_scheduled_is_not_an_accepted_trigger_value(fleet):
    """Only the schedule's own flag may claim `scheduled`: a hook or an
    operator passing it by hand would make a starved schedule look alive."""
    with pytest.raises(SystemExit) as excinfo:
        fleet.run("--trigger", "scheduled")
    assert excinfo.value.code == 2
    assert not os.path.exists(fleet.log)


def test_autodiscover_without_now_refuses_before_the_db(fleet):
    """`--now` is the whole manual trigger; without it nothing runs."""
    assert main(["autodiscover", "--config", fleet.config, "--db", fleet.db,
                 "--audit-log", fleet.log]) == 2
    assert not os.path.exists(fleet.db)
    assert not os.path.exists(fleet.log)


def test_both_verbs_are_in_the_single_command_registry(fleet):
    """`autodiscover` and `proposals` are accepted commands, and the choices
    list in `core/cli/main.py` is the only registry there is -- `core/tui/`
    holds the overview and nothing else, so there is no second menu to add
    them to."""
    # Accepted: each reaches its own argument check instead of argparse's
    # "invalid choice" SystemExit.
    assert main(["autodiscover", "--config", fleet.config, "--db", fleet.db]) == 2
    assert main(["proposals", "--config", fleet.config, "--db", fleet.db]) == 2
    with pytest.raises(SystemExit):
        main(["autodiscovery", "--config", fleet.config])

    source = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                          "core", "cli", "main.py")
    with open(source, encoding="utf-8") as fh:
        text = fh.read()
    assert text.count('choices=["audit"') == 1
    tui = os.path.join(os.path.dirname(os.path.dirname(__file__)), "core", "tui")
    assert sorted(f for f in os.listdir(tui) if f.endswith(".py")) == [
        "__init__.py", "overview.py"]


def test_the_trigger_survives_a_locked_run(fleet):
    """A run that never reached the DB still names what started it: the
    starvation header is read per trigger, so a `locked` record with no
    trigger would hide which schedule is starving."""
    assert fleet.run() == 0
    with open(_db_lock_path(fleet.db), "a") as holder:
        portalocker.lock(holder, portalocker.LOCK_EX)
        try:
            assert fleet.run("--trigger", "post-commit") == 0
        finally:
            portalocker.unlock(holder)
    assert fleet.last_run()["outcome"] == "locked"
    assert fleet.last_run()["trigger"] == "post-commit"


def _schedule_argv():
    """The registry argv the shipped schedule runs, read from its DAG file.

    Text, not YAML: the venv has no YAML parser, and the folded `command: >-`
    block is plain continuation lines under the step.
    """
    dag = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                       "ops", "dagu", "cli-registry-autodiscover.yaml")
    with open(dag, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    schedule = [ln.split(":", 1)[1].strip().strip('"') for ln in lines
                if ln.startswith("schedule:")]
    start = next(i for i, ln in enumerate(lines)
                 if "a2a-cli-registry autodiscover" in ln)
    block = [lines[start]]
    for ln in lines[start + 1:]:
        if not ln.strip().startswith("--"):
            break
        block.append(ln)
    tokens = shlex.split(" ".join(block))
    return schedule, tokens[tokens.index("a2a-cli-registry") + 1:]


def test_the_shipped_schedule_runs_the_same_path_as_scheduled(fleet):
    """The DAG's own argv, with only its host paths swapped for the fixture's,
    records `trigger: scheduled` -- so the schedule reaches the one code path
    the manual and post-commit triggers use, not a copy of it."""
    schedule, argv = _schedule_argv()
    assert len(schedule) == 1 and len(schedule[0].split()) == 5
    assert argv[:2] == ["autodiscover", "--now"]
    assert "--scheduled" in argv and "--trigger" not in argv
    for flag, value in (("--config", fleet.config), ("--db", fleet.db)):
        argv[argv.index(flag) + 1] = value
    assert main([*argv, "--audit-log", fleet.log]) == 0
    record = fleet.last_run()
    assert record["trigger"] == "scheduled"
    assert record["outcome"] == "ok"
    assert len(record["proposed_new"]) == 3


# ==========================================================================
# AC-03: partial failure isolation
# ==========================================================================

#: Sources `ast.parse` refuses, with the class CPython 3.13 raises for each.
#: The AC names SyntaxError, ValueError and RecursionError; `nul_byte` is
#: ValueError up to 3.11 and SyntaxError from 3.12, and `parser_overflow` is
#: MemoryError -- which is why the scan catches a wider set than three.
BROKEN_SOURCES = {
    "syntax_error": "def (:\n",
    "nul_byte": "x = 1\x00\n",
    "deep_nesting": "x = " + "(" * 300 + "1" + ")" * 300 + "\n",
    "recursion": "x = 1" + " + 1" * 100_000 + "\n",
    "parser_overflow": "x = " + "-" * 10_000 + "1\n",
}


@pytest.fixture
def broken_fleet(tmp_path):
    """The healthy pair plus `fixture-broken`, which holds one good CLI so a
    test can prove the good one is not retired when the scan fails."""
    return Fleet(tmp_path, {
        "fixture-a": {"scripts/alpha_cli.py": ALPHA_V1},
        "fixture-b": {
            "scripts/gamma_cli.py": _argparse_source("gamma help v1", "show")},
        "fixture-broken": {
            "scripts/ok_cli.py": _argparse_source("ok help", "run")},
    })


def _only_error(record):
    assert len(record["errors"]) == 1, record["errors"]
    return record["errors"][0]


@pytest.mark.parametrize("label", sorted(BROKEN_SOURCES))
def test_an_unparseable_file_isolates_only_its_project(broken_fleet, label):
    """Every parse failure the AC names ends THAT project's scan, exits 0 with
    `partial`, and leaves the other projects proposed."""
    broken_fleet.path("fixture-broken", "scripts/bad_cli.py").write_text(
        BROKEN_SOURCES[label], encoding="utf-8")

    assert broken_fleet.run() == 0
    record = broken_fleet.last_run()
    assert record["outcome"] == "partial"
    error = _only_error(record)
    assert error["project"] == "fixture-broken"
    assert error["error_class"] in (
        "SyntaxError", "IndentationError", "ValueError", "RecursionError",
        "MemoryError")
    # Class and message only: no traceback, no frame list, no source line.
    assert set(error) == {"project", "error_class", "message"}
    assert "Traceback" not in error["message"]
    assert "\n" not in error["message"]
    assert BROKEN_SOURCES[label].strip() not in error["message"]

    # The other projects completed.
    assert set(broken_fleet.proposals()) == {ALPHA_IDENTITY, GAMMA_IDENTITY}
    assert record["projects_scanned"] == [
        "fixture-a", "fixture-b", "fixture-broken"]


def test_a_missing_project_directory_is_one_error_not_a_dead_run(broken_fleet):
    """A project in the registry whose directory is gone: one error, the rest
    of the fleet still scanned."""
    broken_fleet.write_registry(
        ["fixture-a", "fixture-b", "fixture-broken", "fixture-absent"])

    assert broken_fleet.run() == 0
    record = broken_fleet.last_run()
    assert record["outcome"] == "partial"
    error = _only_error(record)
    assert error["project"] == "fixture-absent"
    assert error["error_class"] == "FileNotFoundError"
    assert set(broken_fleet.proposals()) == {
        ALPHA_IDENTITY, GAMMA_IDENTITY,
        "fixture-broken:scripts/ok_cli.py:__main__"}


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="root reads a 0o000 file, so there is nothing to isolate")
def test_an_unreadable_file_is_one_error_not_a_dead_run(broken_fleet):
    """A candidate the scan may not open ends that project's scan only."""
    unreadable = broken_fleet.path("fixture-broken", "scripts/locked_cli.py")
    unreadable.write_text(_argparse_source("locked", "go"), encoding="utf-8")
    os.chmod(unreadable, 0o000)
    try:
        assert broken_fleet.run() == 0
    finally:
        os.chmod(unreadable, 0o644)

    record = broken_fleet.last_run()
    assert record["outcome"] == "partial"
    error = _only_error(record)
    assert error["project"] == "fixture-broken"
    assert error["error_class"] == "PermissionError"
    assert set(broken_fleet.proposals()) == {ALPHA_IDENTITY, GAMMA_IDENTITY}


def test_a_scan_error_retires_nothing_of_the_broken_project(broken_fleet):
    """"I could not look" must never read as "it is gone": a project whose
    scan raised keeps every proposal and every `cli` row it had."""
    assert broken_fleet.run() == 0
    ok_identity = "fixture-broken:scripts/ok_cli.py:__main__"
    assert broken_fleet.approve(ok_identity) == 0
    assert broken_fleet.proposal(ok_identity).state == "active"

    broken_fleet.path("fixture-broken", "scripts/bad_cli.py").write_text(
        BROKEN_SOURCES["syntax_error"], encoding="utf-8")
    assert broken_fleet.run() == 0

    record = broken_fleet.last_run()
    assert record["outcome"] == "partial"
    assert record["retired"] == []
    assert broken_fleet.proposal(ok_identity).state == "active"
    with broken_fleet.session() as session:
        row = session.get(Cli, "ok_cli")
        assert row is not None and row.enabled is True
    # ...and the deletion case still retires, so the guard above is not just
    # a run that retires nothing ever.
    os.remove(broken_fleet.path("fixture-broken", "scripts/bad_cli.py"))
    os.remove(broken_fleet.path("fixture-broken", "scripts/ok_cli.py"))
    assert broken_fleet.run() == 0
    assert broken_fleet.last_run()["retired"] == [ok_identity]


def test_a_healthy_fleet_reports_ok_not_partial(fleet):
    """The control for `partial`: with nothing broken, `errors` is empty."""
    assert fleet.run() == 0
    assert fleet.last_run()["errors"] == []
    assert fleet.last_run()["outcome"] == "ok"


# ==========================================================================
# AC-04: scan without the lock, reconcile under it
# ==========================================================================

def _hold_lock_during_scan(monkeypatch, db):
    """Make the scan phase run while another writer holds the registry lock,
    and release it before the write phase.

    The lock is the real one: the wrapper calls the real `scan_project` and
    takes `with_file_lock`'s own path through portalocker, which conflicts
    across file descriptions even inside one process.
    """
    real = ad_run.scan_project
    state = {"held": False}

    def wrapper(project, projects_root):
        if not state["held"]:
            state["held"] = True
            with open(_db_lock_path(db), "a") as holder:
                portalocker.lock(holder, portalocker.LOCK_EX)
                try:
                    return real(project, projects_root)
                finally:
                    portalocker.unlock(holder)
        return real(project, projects_root)

    monkeypatch.setattr(ad_run, "scan_project", wrapper)
    return state


def test_a_lock_held_only_during_the_scan_still_succeeds(fleet, monkeypatch):
    """The scan holds no lock, so another writer may hold it throughout the
    scan without costing the run anything."""
    state = _hold_lock_during_scan(monkeypatch, fleet.db)

    assert fleet.run() == 0
    assert state["held"] is True
    assert fleet.last_run()["outcome"] == "ok"
    assert len(fleet.last_run()["proposed_new"]) == 3


def test_the_scan_phase_does_not_hold_the_registry_lock(fleet, monkeypatch):
    """Direct evidence rather than an inference from the test above: during
    the scan, a non-blocking acquire of the registry lock SUCCEEDS."""
    real = ad_run.scan_project
    acquired = []

    def wrapper(project, projects_root):
        with open(_db_lock_path(fleet.db), "a") as probe:
            try:
                portalocker.lock(probe, portalocker.LOCK_EX | portalocker.LOCK_NB)
                acquired.append(True)
                portalocker.unlock(probe)
            except portalocker.LockException:
                acquired.append(False)
        return real(project, projects_root)

    monkeypatch.setattr(ad_run, "scan_project", wrapper)

    assert fleet.run() == 0
    assert acquired == [True, True]


def test_a_lock_held_at_the_write_phase_yields_locked_and_an_untouched_db(fleet):
    """Another mutating command holds the lock when the write phase starts:
    outcome `locked`, exit 0, and the DB file byte-identical."""
    assert fleet.run() == 0
    with open(fleet.db, "rb") as fh:
        before = fh.read()

    with open(_db_lock_path(fleet.db), "a") as holder:
        portalocker.lock(holder, portalocker.LOCK_EX)
        try:
            fleet.path("fixture-a", "scripts/alpha_cli.py").write_text(
                ALPHA_V2, encoding="utf-8")
            assert fleet.run() == 0
        finally:
            portalocker.unlock(holder)

    with open(fleet.db, "rb") as fh:
        assert fh.read() == before
    record = fleet.last_run()
    assert record["outcome"] == "locked"
    assert record["attempts"] == 1
    assert record["proposed_new"] == [] and record["updated"] == []
    # The scan still ran and still reported what it saw.
    # One object per detection (US-CLIREG-AUTODISCOVER-06 run-record schema).
    assert ALPHA_IDENTITY in [d["cli_identity"] for d in record["detected"]]
    # The edit the locked run could not apply lands on the next run.
    assert fleet.run() == 0
    assert _updates_for(fleet.last_run(), ALPHA_IDENTITY)["help_text"]["new"] \
        == "alpha help v2"


def test_a_locked_run_on_a_fresh_db_creates_no_db_file(fleet):
    """The scan opens no DB: with the lock held from the start, the run ends
    `locked` without ever creating the registry file."""
    with open(_db_lock_path(fleet.db), "a") as holder:
        portalocker.lock(holder, portalocker.LOCK_EX)
        try:
            assert fleet.run() == 0
        finally:
            portalocker.unlock(holder)

    assert not os.path.exists(fleet.db)
    assert fleet.last_run()["outcome"] == "locked"
    assert fleet.last_run()["detected"]        # the scan itself did happen


def test_every_transition_is_computed_from_the_read_under_the_lock(
        fleet, monkeypatch):
    """A `cli` row written DURING the scan is still honoured: the reconcile
    phase re-reads `cli` and `cli_proposal` under the lock, so a row that did
    not exist when the walk started is not overwritten by a stale plan."""
    real = ad_run.scan_project
    state = {"done": False}
    alpha_path = str(fleet.path("fixture-a", "scripts/alpha_cli.py"))

    def wrapper(project, projects_root):
        result = real(project, projects_root)
        if not state["done"]:
            state["done"] = True
            # Another writer registers the same file by hand, mid-scan.
            engine = init_db(fleet.db)
            with get_session(engine) as session:
                session.add(Cli(slug="alpha_by_hand", lang="python",
                                project="fixture-a", path=alpha_path,
                                launch_spec="{}", description="by hand",
                                source_class="manual-register", enabled=True))
                session.commit()
        return result

    monkeypatch.setattr(ad_run, "scan_project", wrapper)

    assert fleet.run() == 0
    record = fleet.last_run()
    assert ALPHA_IDENTITY not in record["proposed_new"]
    assert {"cli_identity_or_project": ALPHA_IDENTITY,
            "reason": "already_registered",
            "slug": "alpha_by_hand"} in record["skipped"]
    assert fleet.proposal(ALPHA_IDENTITY) is None


def test_autodiscover_and_the_mutating_commands_share_one_lock_path(tmp_path):
    """The sidecar lock is the registry's, not a private one: a second lock
    file would let a scan and a populate write the same DB at once."""
    db = str(tmp_path / "registry.db")
    assert _db_lock_path(db) == cli_main._db_lock_path(db) == db + ".lock"
