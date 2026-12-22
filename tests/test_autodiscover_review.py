"""US-CLIREG-AUTODISCOVER-07: the review audit trail, the operator docs, and
who owns a `cli` row.

    AC-01  review audit trail       every state-changing review verb appends
                                    one `review` record with both states, the
                                    OS user and the stdin-isatty flag; a
                                    refused verb appends nothing
    AC-02  operator docs            the README documents both verbs and the
                                    two config keys, and the bundled
                                    reference-fleet config runs the scan
    AC-03  lifecycle authority      `cli_proposal.state` is the only
                                    authority, joined to `cli` by slug;
                                    `cli.enabled` is a projection written on
                                    approve and retire only, and only while
                                    the registry owns the row
    AC-04  duplicate registration   a second `cli` row on an active entry's
                                    path is a reported standoff, not a repair

Every test builds its own projects root, project registry, DB and audit log
under `tmp_path`; the one test that reads the repo's own files chdir's to the
repo root itself, so nothing here depends on where pytest was started.
"""
import getpass
import json
import os
import sys

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from core.autodiscover.config import AutodiscoverConfig, load_autodiscover_config
from core.autodiscover.run import run_autodiscover
from core.cli.main import load_config, main
from core.models import Cli, CliProposal
from core.store.db import get_session, init_db

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: A file the scanner accepts: a parser call plus a `__main__` guard is what
#: `classify_standalone` + `scan.detect_file` require, and the description is
#: what becomes `help_text` and then the approved row's description.
CLI_SRC = '''"""Fixture CLI module docstring."""
import argparse


def main():
    parser = argparse.ArgumentParser(description="{desc}")
    parser.parse_args()


if __name__ == "__main__":
    main()
'''


class FakeClock:
    """`run_autodiscover` wants `now()` and `sleep()`. Monotonic so a record
    written later sorts later, without a test waiting for real seconds."""

    def __init__(self, start: float = 1_700_000_000.0):
        self._now = start

    def now(self) -> float:
        self._now += 1.0
        return self._now

    def sleep(self, seconds: float) -> None:          # pragma: no cover - unused
        pass


class Fleet:
    """One tmp_path fleet, plus the scan, the review verbs and the two reads
    every test in this file makes against it."""

    def __init__(self, tmp_path):
        self.root = tmp_path
        self.projects_root = str(tmp_path / "projects")
        self.registry = str(tmp_path / "PROJECT_REGISTRY.md")
        self.db = str(tmp_path / "registry.db")
        self.audit_log = str(tmp_path / "discovery-runs.jsonl")
        os.makedirs(self.projects_root, exist_ok=True)

    # -- inputs ---------------------------------------------------------
    def write_registry(self, projects) -> None:
        lines = ["# Fixture registry", "", "## Active Projects", "",
                 "| Directory | Purpose | Status |",
                 "|-----------|---------|--------|"]
        lines += [f"| `{name}` | fixture | Active |" for name in projects]
        with open(self.registry, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    def write_cli(self, project: str, relpath: str, desc: str = "a fixture cli") -> str:
        path = os.path.join(self.projects_root, project, relpath)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(CLI_SRC.format(desc=desc))
        return path

    def remove_cli(self, project: str, relpath: str) -> None:
        os.unlink(os.path.join(self.projects_root, project, relpath))

    def identity(self, project: str, relpath: str, group: str = "__main__") -> str:
        return f"{project}:{relpath}:{group}"

    # -- actions --------------------------------------------------------
    def scan(self, *, only_project=None, allow_mass_retire=False) -> int:
        import io
        self.stdout = io.StringIO()
        return run_autodiscover(
            db=self.db,
            config=AutodiscoverConfig(project_registry=self.registry,
                                      projects_root=self.projects_root),
            audit_log=self.audit_log, trigger="manual",
            only_project=only_project, allow_mass_retire=allow_mass_retire,
            clock=FakeClock(), stdout=self.stdout)

    def review(self, *argv) -> int:
        """A review verb through the real argv path: `main` is the only caller
        that appends the review record, so a test that called
        `proposals.approve` directly would prove nothing about AC-01."""
        return main(["proposals", *argv, "--db", self.db,
                     "--audit-log", self.audit_log])

    def write_row(self, **fields) -> None:
        """Insert or overwrite a `cli` row the way another writer would --
        `populate` upserts by slug and sets `path`, `source_class` and
        `launch_spec` (`core/populate.py:100-123`), `register_cli.py` does
        `ON CONFLICT(slug) DO UPDATE SET path, launch_spec`."""
        engine = init_db(self.db)
        try:
            with get_session(engine) as session:
                row = session.get(Cli, fields["slug"])
                if row is None:
                    row = Cli(slug=fields["slug"], lang=fields.pop("lang", "python"))
                for key, value in fields.items():
                    setattr(row, key, value)
                session.add(row)
                session.commit()
        finally:
            engine.dispose()

    # -- observations ---------------------------------------------------
    def _read(self):
        """Read through a FRESH engine. `init_db` uses a StaticPool, so a
        reused engine would answer from the writer's own connection and could
        not tell a commit from an open transaction."""
        engine = create_engine(f"sqlite:///{self.db}",
                               connect_args={"check_same_thread": False},
                               poolclass=StaticPool)
        try:
            with Session(engine) as session:
                yield session
        finally:
            engine.dispose()

    def rows(self) -> dict:
        """Every `cli` row as a plain dict of every column, so a test can
        assert byte-identity rather than the three fields it remembered."""
        for session in self._read():
            return {c.slug: dict(c.model_dump()) for c in session.exec(select(Cli)).all()}

    def proposals(self) -> dict:
        for session in self._read():
            return {p.cli_identity: dict(p.model_dump())
                    for p in session.exec(select(CliProposal)).all()}

    def records(self) -> list[dict]:
        if not os.path.exists(self.audit_log):
            return []
        with open(self.audit_log, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def reviews(self) -> list[dict]:
        return [r for r in self.records() if r.get("kind") == "review"]

    def runs(self) -> list[dict]:
        return [r for r in self.records() if r.get("kind") == "run"]

    def skipped(self, run_index: int = -1) -> list[dict]:
        return self.runs()[run_index]["skipped"]

    def reasons(self, run_index: int = -1) -> list[str]:
        return [s.get("reason") for s in self.skipped(run_index)]


@pytest.fixture
def fleet(tmp_path):
    """One project with one CLI, scanned once: the starting point of almost
    every test here is a single `proposed` entry."""
    f = Fleet(tmp_path)
    f.write_registry(["fixture-a"])
    f.write_cli("fixture-a", "scripts/alpha_cli.py", desc="alpha the fixture")
    return f


# ==========================================================================
# AC-01: the review audit trail
# ==========================================================================

def test_approve_then_reject_append_exactly_two_review_records(fleet):
    """The AC's named test: two state changes, two `review` records, right
    states. Approve and reject act on different entries because `--reject`
    applies to `proposed`, which an approved entry no longer is."""
    fleet.write_cli("fixture-a", "scripts/beta_cli.py", desc="beta the fixture")
    assert fleet.scan() == 0
    alpha = fleet.identity("fixture-a", "scripts/alpha_cli.py")
    beta = fleet.identity("fixture-a", "scripts/beta_cli.py")

    assert fleet.review("--approve", alpha) == 0
    assert fleet.review("--reject", beta) == 0

    reviews = fleet.reviews()
    assert len(reviews) == 2
    assert [(r["action"], r["cli_identity"], r["from_state"], r["to_state"])
            for r in reviews] == [
        ("approve", alpha, "proposed", "active"),
        ("reject", beta, "proposed", "rejected"),
    ]
    # Same file as the run record, separated by `kind` and nothing else.
    assert len(fleet.runs()) == 1


def test_review_record_carries_the_user_and_the_isatty_signal(fleet):
    """`user` and `stdin_isatty` are the evidence that distinguishes an
    approval typed at a terminal from one an agent ran through a
    non-interactive shell. A signal, not a control: neither value gates the
    verb, and under pytest stdin is not a tty yet the approval still lands."""
    assert fleet.scan() == 0
    alpha = fleet.identity("fixture-a", "scripts/alpha_cli.py")
    assert fleet.review("--approve", alpha) == 0

    record = fleet.reviews()[0]
    assert record["user"] == getpass.getuser()
    assert record["stdin_isatty"] is sys.stdin.isatty()
    assert isinstance(record["stdin_isatty"], bool)
    assert record["slug"] == "alpha_cli"
    assert isinstance(record["at"], float)
    assert fleet.proposals()[alpha]["state"] == "active"


def test_every_state_changing_verb_appends_one_record(fleet):
    """approve -> revoke -> unreject -> reject: all four verbs, one record
    each, each naming the transition it actually made."""
    assert fleet.scan() == 0
    alpha = fleet.identity("fixture-a", "scripts/alpha_cli.py")
    for argv in (("--approve", alpha), ("--revoke", alpha),
                 ("--unreject", alpha), ("--reject", alpha)):
        assert fleet.review(*argv) == 0

    assert [(r["action"], r["from_state"], r["to_state"]) for r in fleet.reviews()] == [
        ("approve", "proposed", "active"),
        ("revoke", "active", "rejected"),
        ("unreject", "rejected", "proposed"),
        ("reject", "proposed", "rejected"),
    ]


def test_a_refused_verb_appends_nothing(fleet):
    """Exit 1 and no record. A refused review did not happen, so a log that
    recorded it would make the trail unusable as evidence."""
    assert fleet.scan() == 0
    alpha = fleet.identity("fixture-a", "scripts/alpha_cli.py")

    assert fleet.review("--approve", "fixture-a:scripts/nope.py:__main__") == 1
    assert fleet.reviews() == []
    # Wrong current state: --revoke applies to `active`, not `proposed`.
    assert fleet.review("--revoke", alpha) == 1
    assert fleet.reviews() == []

    assert fleet.review("--approve", alpha) == 0
    assert len(fleet.reviews()) == 1
    # Approving twice: the second is refused and leaves the trail at one.
    assert fleet.review("--approve", alpha) == 1
    assert len(fleet.reviews()) == 1


def test_list_is_not_a_state_change_and_appends_nothing(fleet):
    """`--list` reads. Only the four verbs that change state write a record."""
    assert fleet.scan() == 0
    assert fleet.review("--list") == 0
    assert fleet.reviews() == []


# ==========================================================================
# AC-02: the operator docs and the bundled reference fleet
# ==========================================================================

def _readme() -> str:
    with open(os.path.join(REPO_ROOT, "README.md"), encoding="utf-8") as fh:
        return fh.read()


@pytest.mark.parametrize("fragment", [
    "a2a-cli-registry autodiscover --now",
    "--project",
    "--trigger",
    "--retry-locked",
    "--allow-mass-retire",
    "--audit-log",
    "a2a-cli-registry proposals --list",
    "proposals --approve",
    "proposals --reject",
    "proposals --unreject",
    "proposals --revoke",
    "`[autodiscover] project_registry`",
    "`[autodiscover] projects_root`",
])
def test_readme_documents_the_verbs_their_flags_and_the_config_keys(fragment):
    assert fragment in _readme()


def test_readme_states_approval_is_cli_only_and_binds_to_path_not_content():
    """The two properties an operator has to know before approving anything:
    no agent-reachable surface can approve, and what is approved is a path, so
    an edit in place needs no re-approval and whoever can write that path
    inherits the approval."""
    readme = _readme().lower()
    assert "approval is cli-only, and it binds to a path, not to content" in readme
    assert "no op,\nmcp tool, a2a skill or http route that approves" in readme


def test_reference_fleet_config_names_both_autodiscover_keys():
    """`examples/reference-fleet/config.toml` is what the Configuration table
    points at, so the keys must parse there, not just be documented."""
    cfg = load_config(os.path.join(REPO_ROOT, "examples", "reference-fleet",
                                   "config.toml"))
    loaded = load_autodiscover_config(cfg)
    assert loaded.project_registry.endswith(
        os.path.join("examples", "reference-fleet", "PROJECT_REGISTRY.md"))
    assert loaded.projects_root.endswith(
        os.path.join("examples", "reference-fleet", "projects"))


def test_reference_fleet_config_runs_autodiscover_to_exit_zero(tmp_path, monkeypatch):
    """The example config's paths are repo-relative, like `cli_audit_path`
    beside them, so the run is exercised from the repo root. chdir'd here
    rather than assumed: the suite must pass from any directory.

    Exit 0 alone would also be true of a fleet that found nothing, so the
    detection and the untouched catalog are asserted too.
    """
    monkeypatch.chdir(REPO_ROOT)
    db = str(tmp_path / "registry.db")
    log = str(tmp_path / "discovery-runs.jsonl")

    assert main(["autodiscover", "--now",
                 "--config", os.path.join("examples", "reference-fleet", "config.toml"),
                 "--db", db, "--audit-log", log]) == 0

    with open(log, encoding="utf-8") as fh:
        runs = [json.loads(line) for line in fh if line.strip()]
    assert [r["outcome"] for r in runs] == ["ok"]
    assert runs[0]["projects_scanned"] == ["example-project"]
    assert runs[0]["proposed_new"] == [
        "example-project:scripts/greet_cli.py:__main__"]
    # A scan proposes; it never registers.
    engine = init_db(db)
    try:
        with get_session(engine) as session:
            assert session.exec(select(Cli)).all() == []
            assert len(session.exec(select(CliProposal)).all()) == 1
    finally:
        engine.dispose()


# ==========================================================================
# AC-03: lifecycle authority and row ownership
# ==========================================================================

def test_drifted_row_is_reported_and_left_byte_identical_through_the_retire(fleet):
    """The AC's named test. Approve, let `populate` overwrite `source_class`
    and `path`, delete the source, rescan: the entry retires on its own
    authority and the row it no longer owns is not written -- not even the
    `enabled` flag a retire normally clears."""
    assert fleet.scan() == 0
    alpha = fleet.identity("fixture-a", "scripts/alpha_cli.py")
    assert fleet.review("--approve", alpha) == 0
    assert fleet.rows()["alpha_cli"]["source_class"] == "autodiscover"

    fleet.write_row(slug="alpha_cli", source_class="cli_audit",
                    path="/elsewhere/alpha_cli.py",
                    launch_spec='{"kind": "python_module", "entrypoint": "alpha_cli"}')
    before = fleet.rows()

    fleet.remove_cli("fixture-a", "scripts/alpha_cli.py")
    assert fleet.scan() == 0

    assert fleet.proposals()[alpha]["state"] == "retired"
    assert fleet.rows() == before
    assert fleet.rows()["alpha_cli"]["enabled"] is True
    assert "cli_row_drifted:source_class" in fleet.reasons()


def test_enabled_is_a_projection_written_only_on_approve_and_retire(fleet):
    """1 on approve, 0 on retire, and nothing in between: a rescan that finds
    the entry exactly as it approved it writes no `cli` column at all."""
    assert fleet.scan() == 0
    alpha = fleet.identity("fixture-a", "scripts/alpha_cli.py")
    assert fleet.review("--approve", alpha) == 0
    assert fleet.rows()["alpha_cli"]["enabled"] is True

    after_approve = fleet.rows()
    assert fleet.scan() == 0
    assert fleet.rows() == after_approve
    assert fleet.reasons() == []

    fleet.remove_cli("fixture-a", "scripts/alpha_cli.py")
    assert fleet.scan() == 0
    assert fleet.proposals()[alpha]["state"] == "retired"
    assert fleet.rows()["alpha_cli"]["enabled"] is False


def test_ownership_needs_the_path_too_and_a_re_pointed_row_reads_as_drift(fleet):
    """`source_class` still `autodiscover`, `path` moved by another writer:
    the row is no longer this proposal's to write.

    This is also the regression pin for the join. A path lookup would not find
    the re-pointed row at all and would report `cli_row_missing` -- the one
    reason that means "approve it again", which here would add a second row
    for one file.
    """
    assert fleet.scan() == 0
    alpha = fleet.identity("fixture-a", "scripts/alpha_cli.py")
    assert fleet.review("--approve", alpha) == 0
    fleet.write_row(slug="alpha_cli", path="/elsewhere/alpha_cli.py")
    before = fleet.rows()

    assert fleet.scan() == 0

    assert fleet.reasons() == ["cli_row_drifted:path"]
    assert "cli_row_missing" not in fleet.reasons()
    assert fleet.rows() == before
    assert fleet.proposals()[alpha]["state"] == "active"

    # And the retire leaves it alone as well: the entry's state moves, the row
    # it lost does not.
    fleet.remove_cli("fixture-a", "scripts/alpha_cli.py")
    assert fleet.scan() == 0
    assert fleet.proposals()[alpha]["state"] == "retired"
    assert fleet.rows() == before
    assert "cli_row_drifted:path" in fleet.reasons()


def test_a_missing_row_leaves_the_entry_active(fleet):
    """Deleting the row does not retire the entry: `cli_proposal.state` is the
    authority, so the registry reports the gap and waits for the operator."""
    assert fleet.scan() == 0
    alpha = fleet.identity("fixture-a", "scripts/alpha_cli.py")
    assert fleet.review("--approve", alpha) == 0

    engine = init_db(fleet.db)
    try:
        with get_session(engine) as session:
            session.delete(session.get(Cli, "alpha_cli"))
            session.commit()
    finally:
        engine.dispose()

    assert fleet.scan() == 0
    assert fleet.reasons() == ["cli_row_missing"]
    assert fleet.proposals()[alpha]["state"] == "active"
    assert fleet.rows() == {}


def test_an_externally_disabled_row_stays_disabled(fleet):
    """`scripts/disable_missing_path_rows.py` and friends clear `enabled` on
    rows the registry does own. The run reports it and does NOT re-enable:
    re-enabling would make the two writers fight on every schedule tick."""
    assert fleet.scan() == 0
    alpha = fleet.identity("fixture-a", "scripts/alpha_cli.py")
    assert fleet.review("--approve", alpha) == 0
    fleet.write_row(slug="alpha_cli", enabled=False)
    before = fleet.rows()

    assert fleet.scan() == 0

    assert fleet.reasons() == ["cli_row_disabled_externally"]
    assert fleet.rows() == before
    assert fleet.rows()["alpha_cli"]["enabled"] is False
    assert fleet.proposals()[alpha]["state"] == "active"


# ==========================================================================
# AC-04: a second registration of an active path
# ==========================================================================

def test_second_registration_of_an_active_path_is_a_reported_standoff(fleet):
    """The AC's named test. Two rows now claim one file and neither is wrong
    on its own evidence, so the run names both slugs and writes neither."""
    assert fleet.scan() == 0
    alpha = fleet.identity("fixture-a", "scripts/alpha_cli.py")
    assert fleet.review("--approve", alpha) == 0
    approved_path = fleet.rows()["alpha_cli"]["path"]

    fleet.write_row(slug="alpha-hand", path=approved_path,
                    source_class="manual-register", project="fixture-a")
    before = fleet.rows()
    assert set(before) == {"alpha_cli", "alpha-hand"}

    assert fleet.scan() == 0

    assert fleet.skipped() == [{
        "cli_identity_or_project": alpha,
        "reason": "duplicate_registration",
        "slug": "alpha_cli",
        "other_slug": "alpha-hand",
    }]
    assert fleet.rows() == before
    assert fleet.proposals()[alpha]["state"] == "active"


def test_the_standoff_is_not_counted_as_already_registered(fleet):
    """`already_registered` is the good-news skip -- a hand run beat the scan
    to a file nobody had approved. A duplicate on an ACTIVE entry is the
    opposite, and the value check that reads those counts must not be told the
    fleet is already covered."""
    assert fleet.scan() == 0
    alpha = fleet.identity("fixture-a", "scripts/alpha_cli.py")
    assert fleet.review("--approve", alpha) == 0
    fleet.write_row(slug="alpha-hand", path=fleet.rows()["alpha_cli"]["path"],
                    source_class="manual-register")

    assert fleet.scan() == 0

    assert "already_registered" not in fleet.reasons()
    assert "already_registered: 0" in fleet.stdout.getvalue()


def test_revoke_resolves_the_standoff_and_touches_only_its_own_row(fleet):
    """The operator's exit from the standoff: revoke disables the entry's own
    row and leaves the other registration to whatever path owns it."""
    assert fleet.scan() == 0
    alpha = fleet.identity("fixture-a", "scripts/alpha_cli.py")
    assert fleet.review("--approve", alpha) == 0
    fleet.write_row(slug="alpha-hand", path=fleet.rows()["alpha_cli"]["path"],
                    source_class="manual-register")
    other_before = fleet.rows()["alpha-hand"]

    assert fleet.review("--revoke", alpha) == 0

    assert fleet.proposals()[alpha]["state"] == "rejected"
    assert fleet.rows()["alpha_cli"]["enabled"] is False
    assert fleet.rows()["alpha-hand"] == other_before

    # The next scan still sees the source, and the rejection is sticky: the
    # entry does not return to `proposed`, its disabled row is not re-enabled,
    # and the standoff is no longer reported as one -- a revoked entry claims
    # no path, so the surviving registration is simply the row that covers it.
    disabled_before = fleet.rows()
    assert fleet.scan() == 0
    assert fleet.proposals()[alpha]["state"] == "rejected"
    assert fleet.rows() == disabled_before
    assert "duplicate_registration" not in fleet.reasons()
