"""US-CLIREG-AUTODISCOVER-09: the operations surface.

AC-01 starvation header, AC-02 revoke, AC-03 value-check counts,
AC-04 single-project run.

Every test runs against a `--db` under `tmp_path`. The live registry at
`~/.hermes/cli-registry.db` is never opened by this file.
"""
import hashlib
import json
import os
import shutil

import pytest
from sqlmodel import select

from core.autodiscover import proposals as ad_proposals
from core.autodiscover.audit import (
    append_record, review_record, starvation_header,
)
from core.autodiscover.reconcile import AUTODISCOVER_SOURCE_CLASS
from core.catalog.queries import describe_cli
from core.cli.main import main
from core.models import Cli, CliProposal
from core.store.db import get_session, init_db, with_file_lock

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "autodiscover")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _run_record(started_at, outcome, **extra):
    record = {"kind": "run", "started_at": started_at, "outcome": outcome,
              "run_id": f"r-{started_at}", "trigger": "manual",
              "projects_scanned": [], "attempts": 1}
    record.update(extra)
    return record


def _write_log(path, records):
    """Write raw lines: a test needs to put a TRUNCATED line in the file, which
    append_record cannot produce on purpose."""
    with open(path, "w", encoding="utf-8") as fh:
        for record in records:
            fh.write((record if isinstance(record, str) else json.dumps(record)) + "\n")


@pytest.fixture
def fleet(tmp_path):
    """A writable copy of the fixture projects plus a config pointing at it.

    Copied rather than read in place because several tests delete a source
    file to make it disappear from the scan.
    """
    root = tmp_path / "projects"
    shutil.copytree(os.path.join(FIXTURES, "projects"), root)
    registry = tmp_path / "PROJECT_REGISTRY.md"
    shutil.copy(os.path.join(FIXTURES, "PROJECT_REGISTRY.md"), registry)
    config = tmp_path / "config.toml"
    config.write_text(
        "[autodiscover]\n"
        f'project_registry = "{registry}"\n'
        f'projects_root = "{root}"\n',
        encoding="utf-8")

    class Fleet:
        def __init__(self):
            self.root = root
            self.config = str(config)
            self.db = str(tmp_path / "registry.db")
            self.log = str(tmp_path / "runs.jsonl")

        def run(self, *extra):
            return main(["autodiscover", "--now", "--config", self.config,
                         "--db", self.db, "--audit-log", self.log, *extra])

        def records(self):
            with open(self.log, encoding="utf-8") as fh:
                return [json.loads(line) for line in fh if line.strip()]

        def runs(self):
            return [r for r in self.records() if r["kind"] == "run"]

        def session(self):
            return get_session(init_db(self.db))

    return Fleet()


def _sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _cli_dump(session):
    return [(c.slug, c.path, c.enabled, c.source_class, c.description,
             c.launch_spec) for c in session.exec(select(Cli).order_by(Cli.slug)).all()]


# --------------------------------------------------------------------------
# AC-01: the lock-starvation header
# --------------------------------------------------------------------------

def test_header_names_last_ok_run_and_counts_locked_after_it(tmp_path):
    """An ok run followed by three locked runs -> that run's started_at, ok, 3."""
    log = tmp_path / "runs.jsonl"
    _write_log(log, [_run_record(100.0, "ok")]
               + [_run_record(200.0 + i, "locked") for i in range(3)])
    header = starvation_header(str(log))
    assert "last successful run: 100.0 (ok)" in header
    assert "locked/failed since: 3" in header


def test_header_says_never_with_the_whole_log_count(tmp_path):
    """No ok|partial run at all -> `never`, and the count spans the whole log."""
    log = tmp_path / "runs.jsonl"
    _write_log(log, [_run_record(100.0 + i, "locked") for i in range(3)])
    header = starvation_header(str(log))
    assert "last successful run: never" in header
    assert "locked/failed since: 3" in header


@pytest.mark.parametrize("make_log", ["missing", "empty"])
def test_header_on_missing_or_empty_log(tmp_path, make_log):
    """A log that does not exist yet reads the same as an empty one: never, 0."""
    log = tmp_path / "runs.jsonl"
    if make_log == "empty":
        log.write_text("", encoding="utf-8")
    header = starvation_header(str(log))
    assert "last successful run: never" in header
    assert "locked/failed since: 0" in header
    assert "unreadable" not in header


def test_header_counts_malformed_lines_as_unreadable(tmp_path):
    """A truncated line is skipped and counted, never raised: the log is
    self-written and can lose its last line on a crash."""
    log = tmp_path / "runs.jsonl"
    _write_log(log, [_run_record(100.0, "ok"),
                     '{"kind": "run", "started_at": 150.0, "outc',
                     _run_record(200.0, "locked")])
    header = starvation_header(str(log))
    assert "last successful run: 100.0 (ok)" in header
    assert "locked/failed since: 1" in header
    assert "unreadable: 1" in header


def test_header_ignores_review_records(tmp_path):
    """A review record between two runs is neither starved nor unreadable.

    Both kinds share the log, and a review record carries no `outcome` or
    `started_at` at all -- so a reader that skipped the `kind` filter would
    count an operator rejecting a proposal as log corruption. The record is
    built by `review_record` itself, so this test cannot drift from what the
    writer actually emits.
    """
    log = tmp_path / "runs.jsonl"
    _write_log(log, [
        _run_record(100.0, "ok"),
        review_record("reject", "p:scripts/x.py:__main__", None,
                      "proposed", "rejected"),
        _run_record(200.0, "locked"),
    ])
    header = starvation_header(str(log))
    assert "last successful run: 100.0 (ok)" in header
    assert "locked/failed since: 1" in header
    assert "unreadable" not in header


def test_header_escapes_control_characters_in_started_at(tmp_path):
    """started_at is CLI-sourced (it comes back from --audit-log's file), so it
    is escaped before it reaches the terminal."""
    log = tmp_path / "runs.jsonl"
    _write_log(log, [_run_record("2026-12-17\x1b[31m", "ok")])
    header = starvation_header(str(log))
    assert "\x1b" not in header
    assert "\\x1b[31m" in header


def test_list_prints_the_header_first(fleet, capsys):
    """`proposals --list` leads with the header, before any proposal block.

    First, not merely present: an operator scanning the output decides whether
    to trust the queue from that line, and a header buried under 106 proposal
    blocks is a header nobody reads.
    """
    assert fleet.run() == 0
    append_record(fleet.log, _run_record(900.0, "locked"))
    capsys.readouterr()
    assert main(["proposals", "--list", "--db", fleet.db,
                 "--audit-log", fleet.log]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("last successful run: ")
    assert "locked/failed since: 1" in lines[0]
    # The proposals themselves still follow it.
    assert any(ALPHA in line for line in lines[1:])


def test_list_escapes_control_characters_in_help_text(fleet, tmp_path, capsys):
    """help_text is a docstring from a file found on disk. An ANSI sequence in
    it would repaint the screen of the operator deciding whether to trust that
    very file."""
    target = fleet.root / "fixture-a" / "scripts" / "alpha_cli.py"
    target.write_text(
        'import argparse\n\n\n'
        'def main() -> int:\n'
        '    p = argparse.ArgumentParser(description="Alpha \\x1b[31mred")\n'
        '    p.parse_args()\n'
        '    return 0\n\n\n'
        'if __name__ == "__main__":\n'
        '    raise SystemExit(main())\n'.replace("\\x1b", "\x1b"),
        encoding="utf-8")
    assert fleet.run("--project", "fixture-a") == 0
    capsys.readouterr()
    assert main(["proposals", "--list", "--db", fleet.db,
                 "--audit-log", fleet.log]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "\\x1b[31mred" in out


# --------------------------------------------------------------------------
# AC-02: revoke an approval
# --------------------------------------------------------------------------

def _approve_one(fleet, identity):
    return main(["proposals", "--approve", identity, "--db", fleet.db,
                 "--audit-log", fleet.log])


def _identity(project, relpath):
    return f"{project}:{relpath}:__main__"


ALPHA = _identity("fixture-a", os.path.join("scripts", "alpha_cli.py"))


def test_revoke_moves_active_to_rejected_and_disables_the_owned_row(fleet):
    """approve then revoke -> rejected, row enabled=0, describe_cli null, one
    review record with action revoke."""
    assert fleet.run() == 0
    assert _approve_one(fleet, ALPHA) == 0
    assert main(["proposals", "--revoke", ALPHA, "--db", fleet.db,
                 "--audit-log", fleet.log]) == 0
    with fleet.session() as session:
        proposal = session.get(CliProposal, ALPHA)
        assert proposal.state == "rejected"
        row = session.get(Cli, "alpha_cli")
        assert row.enabled is False
        assert describe_cli(session, "alpha_cli") is None
    revokes = [r for r in fleet.records()
               if r["kind"] == "review" and r["action"] == "revoke"]
    assert len(revokes) == 1
    assert revokes[0]["from_state"] == "active"
    assert revokes[0]["to_state"] == "rejected"


def test_revoked_entry_stays_rejected_when_the_source_is_still_there(fleet):
    """A revocation is sticky like any rejection: a rescan that still sees the
    file does not put it back in the queue."""
    assert fleet.run() == 0
    assert _approve_one(fleet, ALPHA) == 0
    assert main(["proposals", "--revoke", ALPHA, "--db", fleet.db,
                 "--audit-log", fleet.log]) == 0
    assert fleet.run() == 0
    with fleet.session() as session:
        assert session.get(CliProposal, ALPHA).state == "rejected"
    skips = fleet.runs()[-1]["skipped"]
    assert any(s["cli_identity_or_project"] == ALPHA
               and s["reason"] == "previously_rejected" for s in skips)


def test_revoking_a_non_active_identity_exits_1_and_changes_nothing(fleet):
    """Revoke twice: the second exits 1, the DB is byte-identical and no new
    audit record is appended."""
    assert fleet.run() == 0
    assert _approve_one(fleet, ALPHA) == 0
    assert main(["proposals", "--revoke", ALPHA, "--db", fleet.db,
                 "--audit-log", fleet.log]) == 0
    before_db = _sha(fleet.db)
    before_records = len(fleet.records())
    assert main(["proposals", "--revoke", ALPHA, "--db", fleet.db,
                 "--audit-log", fleet.log]) == 1
    assert _sha(fleet.db) == before_db
    assert len(fleet.records()) == before_records


def test_revoke_leaves_an_unowned_row_alone_and_says_so(fleet, capsys):
    """A row that drifted to another feed keeps its state; the proposal is
    still revoked, because cli_proposal.state is the authority."""
    assert fleet.run() == 0
    assert _approve_one(fleet, ALPHA) == 0
    with fleet.session() as session:
        row = session.get(Cli, "alpha_cli")
        row.source_class = "cli_audit"
        session.add(row)
        session.commit()
    capsys.readouterr()
    assert main(["proposals", "--revoke", ALPHA, "--db", fleet.db,
                 "--audit-log", fleet.log]) == 0
    out = capsys.readouterr().out
    assert "left as it is" in out
    with fleet.session() as session:
        assert session.get(CliProposal, ALPHA).state == "rejected"
        row = session.get(Cli, "alpha_cli")
        assert row.enabled is True
        assert row.source_class == "cli_audit"


def test_unreject_then_approve_re_enables_the_same_row(fleet):
    """The only way back from a revoke, and it reuses the row rather than
    inserting a second one for the same tool."""
    assert fleet.run() == 0
    assert _approve_one(fleet, ALPHA) == 0
    assert main(["proposals", "--revoke", ALPHA, "--db", fleet.db,
                 "--audit-log", fleet.log]) == 0
    assert main(["proposals", "--unreject", ALPHA, "--db", fleet.db,
                 "--audit-log", fleet.log]) == 0
    assert _approve_one(fleet, ALPHA) == 0
    with fleet.session() as session:
        rows = session.exec(select(Cli)).all()
        assert [r.slug for r in rows] == ["alpha_cli"]
        assert rows[0].enabled is True
        assert session.get(CliProposal, ALPHA).state == "active"


# --------------------------------------------------------------------------
# AC-03: the value check before the schedule is enabled
# --------------------------------------------------------------------------

def test_run_prints_labelled_proposed_new_and_already_registered(fleet, capsys):
    """One unregistered and one already-registered source -> proposed_new: 1
    and already_registered: 1 on stdout.

    These two numbers are the schedule's whole premise: if proposed_new is 0,
    no governed project gains CLIs that an existing path misses, and the DAG
    is never created.
    """
    # Pre-register beta_cli by hand, exactly as register_cli.py would.
    engine = init_db(fleet.db)
    beta = str(fleet.root / "fixture-a" / "scripts" / "beta_cli.py")
    with get_session(engine) as session:
        session.add(Cli(slug="beta_cli", lang="python", project="fixture-a",
                        path=beta, source_class="manual-register"))
        session.commit()
    capsys.readouterr()
    assert main(["autodiscover", "--now", "--project", "fixture-a",
                 "--config", fleet.config, "--db", fleet.db,
                 "--audit-log", fleet.log]) == 0
    out = capsys.readouterr().out
    assert "proposed_new: 1" in out
    assert "already_registered: 1" in out


def test_already_registered_row_is_never_touched_by_a_run(fleet):
    """The dedup skip reports; it does not repair, re-point or disable."""
    engine = init_db(fleet.db)
    beta = str(fleet.root / "fixture-a" / "scripts" / "beta_cli.py")
    with get_session(engine) as session:
        session.add(Cli(slug="beta_cli", lang="python", project="fixture-a",
                        path=beta, source_class="manual-register"))
        session.commit()
        before = _cli_dump(session)
    assert fleet.run() == 0
    with fleet.session() as session:
        assert _cli_dump(session) == before


# --------------------------------------------------------------------------
# AC-04: the single-project run
# --------------------------------------------------------------------------

def test_project_run_scans_and_audits_only_the_named_project(fleet):
    assert fleet.run("--project", "fixture-a") == 0
    record = fleet.runs()[-1]
    assert record["projects_scanned"] == ["fixture-a"]
    assert record["trigger"] == "manual"
    assert all(i.startswith("fixture-a:") for i in record["proposed_new"])


def test_trigger_is_recorded(fleet):
    assert fleet.run("--project", "fixture-a", "--trigger", "post-commit") == 0
    assert fleet.runs()[-1]["trigger"] == "post-commit"


def test_scheduled_is_not_an_accepted_trigger_value(fleet):
    """Only the schedule sets `scheduled`, through its own flag."""
    with pytest.raises(SystemExit):
        fleet.run("--trigger", "scheduled")


@pytest.mark.parametrize("name", ["../outside", "not-listed"])
def test_bad_project_exits_2_before_the_lock_and_the_db(fleet, name):
    """A name that fails the check or is absent from the registry costs one
    stderr line: no DB file, no audit record, no lock taken."""
    assert fleet.run("--project", name) == 2
    assert not os.path.exists(fleet.db)
    assert not os.path.exists(fleet.log)


def test_bad_project_leaves_an_existing_db_and_log_unchanged(fleet):
    assert fleet.run("--project", "fixture-a") == 0
    before_db, before_log = _sha(fleet.db), _sha(fleet.log)
    assert fleet.run("--project", "not-listed") == 2
    assert (_sha(fleet.db), _sha(fleet.log)) == (before_db, before_log)


def test_project_run_reconciles_only_that_projects_entries(fleet):
    """Two projects with an active entry each, both sources deleted:
    `--project fixture-a` retires fixture-a's entry only, and fixture-b's is
    neither changed nor reported."""
    gamma = _identity("fixture-b", os.path.join("scripts", "gamma_cli.py"))
    assert fleet.run() == 0
    assert _approve_one(fleet, ALPHA) == 0
    assert _approve_one(fleet, gamma) == 0
    os.remove(fleet.root / "fixture-a" / "scripts" / "alpha_cli.py")
    os.remove(fleet.root / "fixture-b" / "scripts" / "gamma_cli.py")

    assert fleet.run("--project", "fixture-a") == 0
    with fleet.session() as session:
        assert session.get(CliProposal, ALPHA).state == "retired"
        assert session.get(Cli, "alpha_cli").enabled is False
        assert session.get(CliProposal, gamma).state == "active"
        assert session.get(Cli, "gamma_cli").enabled is True
    record = fleet.runs()[-1]
    assert record["retired"] == [ALPHA]
    assert all(s["cli_identity_or_project"] != gamma for s in record["skipped"])


def test_project_run_does_not_report_projects_it_never_read(fleet):
    """`project_not_in_registry` applies to a full run only: a single-project
    run has no opinion about projects it did not scan."""
    assert fleet.run() == 0
    engine = init_db(fleet.db)
    with get_session(engine) as session:
        session.add(CliProposal(cli_identity="gone:scripts/x.py:__main__",
                                project="gone", path="/nowhere/x.py",
                                command_group="__main__"))
        session.commit()
    assert fleet.run("--project", "fixture-a") == 0
    reasons = [s["reason"] for s in fleet.runs()[-1]["skipped"]]
    assert "project_not_in_registry" not in reasons
    assert fleet.run() == 0
    reasons = [s["reason"] for s in fleet.runs()[-1]["skipped"]]
    assert "project_not_in_registry" in reasons


class _FakeClock:
    """Records sleeps instead of taking them. Same shape as run._RealClock."""

    def __init__(self, on_sleep=None):
        self.sleeps = []
        self._on_sleep = on_sleep
        self._t = 1_700_000_000.0

    def now(self) -> float:
        self._t += 1.0
        return self._t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self._on_sleep is not None:
            self._on_sleep()


def _config_of(fleet):
    from core.autodiscover.config import load_autodiscover_config
    from core.cli.main import load_config
    return load_autodiscover_config(load_config(fleet.config))


def test_retry_succeeds_once_the_lock_is_released(fleet):
    """Lock held for the first attempt only, --retry-locked 3 -> ok,
    attempts 2, and the clock saw exactly one 30 s sleep."""
    from core.autodiscover.run import RETRY_SLEEP_SECONDS, run_autodiscover
    holder = with_file_lock(fleet.db + ".lock")
    holder.__enter__()
    released = []

    def _release():
        if not released:
            holder.__exit__(None, None, None)
            released.append(True)

    clock = _FakeClock(on_sleep=_release)
    rc = run_autodiscover(db=fleet.db, config=_config_of(fleet),
                          audit_log=fleet.log, trigger="post-commit",
                          only_project="fixture-a", retry_locked=3, clock=clock)
    assert rc == 0
    record = fleet.runs()[-1]
    assert record["outcome"] == "ok"
    assert record["attempts"] == 2
    assert clock.sleeps == [RETRY_SLEEP_SECONDS]


def test_retries_exhausted_ends_locked_with_the_db_untouched(fleet):
    """Lock held throughout, --retry-locked 1 -> locked, attempts 2, and the
    DB file is byte-identical. Exit 0: this is the tidy failure AC-01's
    header exists to make visible."""
    from core.autodiscover.run import run_autodiscover
    assert fleet.run("--project", "fixture-a") == 0
    before = _sha(fleet.db)
    clock = _FakeClock()
    with with_file_lock(fleet.db + ".lock"):
        rc = run_autodiscover(db=fleet.db, config=_config_of(fleet),
                              audit_log=fleet.log, trigger="post-commit",
                              only_project="fixture-a", retry_locked=1,
                              clock=clock)
    assert rc == 0
    record = fleet.runs()[-1]
    assert record["outcome"] == "locked"
    assert record["attempts"] == 2
    assert len(clock.sleeps) == 1
    assert _sha(fleet.db) == before


def test_locked_run_still_appends_exactly_one_record(fleet):
    from core.autodiscover.run import run_autodiscover
    with with_file_lock(fleet.db + ".lock"):
        assert run_autodiscover(db=fleet.db, config=_config_of(fleet),
                                audit_log=fleet.log, trigger="manual",
                                only_project="fixture-a", retry_locked=0,
                                clock=_FakeClock()) == 0
    assert len(fleet.runs()) == 1


@pytest.mark.parametrize("command", ["autodiscover", "proposals"])
def test_unknown_argument_exits_2_naming_the_token(fleet, command, capsys):
    """parse_known_args drops an unknown flag silently, so a renamed one would
    become a no-op. For these two commands it is refused instead."""
    capsys.readouterr()
    rc = main([command, "--now", "--db", fleet.db, "--nonsense-flag", "x"])
    assert rc == 2
    assert "--nonsense-flag" in capsys.readouterr().err
    assert not os.path.exists(fleet.db)


def test_hook_argv_contract_parses(fleet):
    """The literal argv US-CLIREG-AUTODISCOVER-10's post-commit hook starts.

    A flag rename fails HERE, in the suite, instead of in a detached hook run
    whose only trace is a line in post-commit.log.
    """
    argv = ["autodiscover", "--now", "--project", "00_Governance",
            "--trigger", "post-commit", "--retry-locked", "3",
            "--config", fleet.config, "--db", fleet.db,
            "--audit-log", fleet.log]
    assert main(argv) == 0
    record = fleet.runs()[-1]
    assert record["projects_scanned"] == ["00_Governance"]
    assert record["trigger"] == "post-commit"
    assert record["attempts"] == 1
    assert record["proposed_new"] == [
        _identity("00_Governance", os.path.join("scripts", "gov_cli.py"))]


def test_hook_argv_contract_rejects_a_renamed_retry_flag(fleet, capsys):
    capsys.readouterr()
    rc = main(["autodiscover", "--now", "--project", "00_Governance",
               "--trigger", "post-commit", "--retry-lock", "3",
               "--config", fleet.config, "--db", fleet.db,
               "--audit-log", fleet.log])
    assert rc == 2
    assert "--retry-lock" in capsys.readouterr().err


def test_empty_project_registry_ends_the_run_failed(fleet, tmp_path):
    """(b) of the registry-input guard: zero valid projects is a broken input,
    not an empty fleet. It holds whether or not --project is given."""
    empty = tmp_path / "EMPTY_REGISTRY.md"
    empty.write_text("## Active Projects\n\n| Directory | Purpose | Status |\n",
                     encoding="utf-8")
    config = tmp_path / "empty.toml"
    config.write_text("[autodiscover]\n"
                      f'project_registry = "{empty}"\n'
                      f'projects_root = "{fleet.root}"\n', encoding="utf-8")
    rc = main(["autodiscover", "--now", "--config", str(config),
               "--db", fleet.db, "--audit-log", fleet.log])
    assert rc == 1
    record = fleet.runs()[-1]
    assert record["outcome"] == "failed"
    assert record["errors"][0]["error_class"] == "EmptyProjectRegistry"


def test_invalid_project_name_in_the_registry_is_skipped_not_scanned(fleet):
    assert fleet.run() == 0
    skips = fleet.runs()[-1]["skipped"]
    assert any(s["cli_identity_or_project"] == "../outside"
               and s["reason"] == "invalid_project_name" for s in skips)


def test_a_scan_writes_no_cli_row(fleet):
    """The invariant the whole package exists to hold."""
    assert fleet.run() == 0
    with fleet.session() as session:
        assert session.exec(select(Cli)).all() == []
        assert len(session.exec(select(CliProposal)).all()) == 4


def test_approve_is_the_only_writer_and_writes_a_register_cli_shaped_row(fleet):
    assert fleet.run() == 0
    assert _approve_one(fleet, ALPHA) == 0
    with fleet.session() as session:
        row = session.get(Cli, "alpha_cli")
        assert row.source_class == AUTODISCOVER_SOURCE_CLASS
        assert row.lang == "python"
        assert row.description == "Alpha tool"
        assert json.loads(row.launch_spec) == json.loads(
            ad_proposals.launch_spec_for("alpha_cli", row.path))
