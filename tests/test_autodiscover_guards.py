"""US-CLIREG-AUTODISCOVER-08: the four guards between a bad scan input and the
registry.

    AC-01  mass-retire breaker       a scan that would retire >= 3 entries AND
                                     >= 30 % of a project retires none of them
    AC-02  registry-input guards     a project dropped from the registry keeps
                                     its entries; a registry with no valid
                                     project fails the run before the lock
    AC-03  transaction boundaries    each review verb and the reconcile phase
                                     commit their `cli` and `cli_proposal`
                                     writes together or not at all
    AC-04  slug continuity on move   approving a moved file re-points the
                                     retired row in place and keeps its slug

Every test builds its own project tree, project registry and DB under
`tmp_path`: nothing here reads the live `~/projects` or the live registry DB,
and no test depends on the directory pytest was started from.
"""
import json
import os

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from core.autodiscover import proposals as ad_proposals
from core.autodiscover import reconcile as ad_reconcile
from core.autodiscover.audit import read_run_records
from core.autodiscover.config import AutodiscoverConfig
from core.autodiscover.run import run_autodiscover
from core.models import Cli, CliProposal
from core.store.db import get_session, init_db

# A file the scanner accepts: a parser call plus a `__main__` guard is what
# `classify_standalone` + `scan.detect_file` require. The description is what
# becomes `help_text`, and after approval the `cli` row's description.
CLI_SRC = '''"""Fixture CLI module docstring."""
import argparse


def main():
    parser = argparse.ArgumentParser(description="{desc}")
    parser.parse_args()


if __name__ == "__main__":
    main()
'''


class FakeClock:
    """`run_autodiscover` wants `now()` and `sleep()`; the retry path must be
    observable without a test actually waiting 30 s."""

    def __init__(self, start: float = 1_700_000_000.0):
        self._now = start
        self.slept: list[float] = []

    def now(self) -> float:
        self._now += 1.0
        return self._now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


class Fleet:
    """One tmp_path fleet: a projects root, a project registry, a DB and an
    audit log, plus the two calls every test makes against them."""

    def __init__(self, tmp_path):
        self.root = tmp_path
        self.projects_root = str(tmp_path / "projects")
        self.registry = str(tmp_path / "PROJECT_REGISTRY.md")
        self.db = str(tmp_path / "registry.db")
        self.audit_log = str(tmp_path / "discovery-runs.jsonl")
        os.makedirs(self.projects_root, exist_ok=True)

    # -- inputs ---------------------------------------------------------
    def write_registry(self, projects, heading: str = "## Active Projects") -> None:
        lines = ["# Fixture registry", "", heading, "",
                 "| Directory | Purpose | Status |",
                 "|-----------|---------|--------|"]
        lines += [f"| `{name}` | fixture | Active |" for name in projects]
        lines += ["", "## Archived", "",
                  "| Directory | Purpose | Status |",
                  "|-----------|---------|--------|",
                  "| `fixture-archived` | never scanned | Parked |"]
        with open(self.registry, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    def write_cli(self, project: str, relpath: str, desc: str = "a fixture cli") -> str:
        path = os.path.join(self.projects_root, project, relpath)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(CLI_SRC.format(desc=desc))
        return path

    def write_config(self) -> str:
        """The `[autodiscover]` TOML the `--config` flag reads, with absolute
        paths, so a test can drive the real argv path end to end."""
        path = str(self.root / "config.toml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("[autodiscover]\n"
                     f'project_registry = "{self.registry}"\n'
                     f'projects_root = "{self.projects_root}"\n')
        return path

    def remove_cli(self, project: str, relpath: str) -> None:
        os.unlink(os.path.join(self.projects_root, project, relpath))

    def identity(self, project: str, relpath: str, group: str = "__main__") -> str:
        return f"{project}:{relpath}:{group}"

    # -- actions --------------------------------------------------------
    def scan(self, *, only_project=None, allow_mass_retire=False,
             clock=None, trigger="manual") -> int:
        import io
        self.stdout = io.StringIO()
        return run_autodiscover(
            db=self.db,
            config=AutodiscoverConfig(project_registry=self.registry,
                                      projects_root=self.projects_root),
            audit_log=self.audit_log, trigger=trigger,
            only_project=only_project, allow_mass_retire=allow_mass_retire,
            clock=clock or FakeClock(), stdout=self.stdout)

    def approve(self, cli_identity: str, slug: str | None = None) -> dict:
        """The review verb at the function seam, with its own session — the
        `proposals` command's shape minus argv parsing and the audit append."""
        engine = init_db(self.db)
        try:
            with get_session(engine) as session:
                return ad_proposals.approve(session, cli_identity, slug, 1_700_000_100.0)
        finally:
            engine.dispose()

    # -- observations ---------------------------------------------------
    def state(self) -> tuple[dict, dict]:
        """(cli rows, cli_proposal rows) as plain dicts, read through a FRESH
        engine. `init_db` uses a StaticPool, so a reused engine would answer
        from the same connection the writer held and could not distinguish a
        commit from an open transaction."""
        if not os.path.exists(self.db):
            return {}, {}
        engine = create_engine(f"sqlite:///{self.db}",
                               connect_args={"check_same_thread": False},
                               poolclass=StaticPool)
        try:
            with Session(engine) as session:
                clis = {c.slug: {"slug": c.slug, "path": c.path,
                                 "enabled": bool(c.enabled),
                                 "project": c.project,
                                 "description": c.description,
                                 "launch_spec": c.launch_spec,
                                 "source_class": c.source_class}
                        for c in session.exec(select(Cli)).all()}
                props = {p.cli_identity: {"cli_identity": p.cli_identity,
                                          "state": p.state, "slug": p.slug,
                                          "project": p.project, "path": p.path}
                         for p in session.exec(select(CliProposal)).all()}
            return clis, props
        finally:
            engine.dispose()

    def last_run(self) -> dict:
        runs, _unreadable = read_run_records(self.audit_log)
        assert runs, "no run record was appended"
        return runs[-1]

    def review_records(self) -> list[dict]:
        if not os.path.exists(self.audit_log):
            return []
        with open(self.audit_log, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()
                    and json.loads(line).get("kind") == "review"]


@pytest.fixture
def fleet(tmp_path):
    return Fleet(tmp_path)


def _approved_project(fleet: Fleet, project: str, names: list[str]) -> list[str]:
    """Detect and approve one CLI per name, returning their identities."""
    for name in names:
        fleet.write_cli(project, f"scripts/{name}.py", desc=f"{name} does a thing")
    assert fleet.scan() == 0
    identities = [fleet.identity(project, f"scripts/{name}.py") for name in names]
    for identity in identities:
        fleet.approve(identity)
    return identities


# ---------------------------------------------------------------------------
# AC-01: the mass-retire breaker
# ---------------------------------------------------------------------------

def test_ac01_breaker_retires_none_of_the_project_and_reports_partial(fleet):
    fleet.write_registry(["fixture-a"])
    identities = _approved_project(fleet, "fixture-a", ["alpha_cli", "beta_cli",
                                                        "gamma_cli", "delta_cli"])
    for name in ("alpha_cli", "beta_cli", "gamma_cli", "delta_cli"):
        fleet.remove_cli("fixture-a", f"scripts/{name}.py")

    assert fleet.scan() == 0

    clis, props = fleet.state()
    assert [props[i]["state"] for i in identities] == ["active"] * 4
    assert all(row["enabled"] for row in clis.values())
    record = fleet.last_run()
    assert record["outcome"] == "partial"
    assert record["retired"] == []
    assert record["errors"] == [{"project": "fixture-a",
                                 "error_class": "MassRetireBreaker",
                                 "message": "4/4 entries would retire"}]


def test_ac01_allow_mass_retire_bypasses_the_breaker_for_that_run(fleet):
    fleet.write_registry(["fixture-a"])
    identities = _approved_project(fleet, "fixture-a", ["alpha_cli", "beta_cli",
                                                        "gamma_cli", "delta_cli"])
    for name in ("alpha_cli", "beta_cli", "gamma_cli", "delta_cli"):
        fleet.remove_cli("fixture-a", f"scripts/{name}.py")

    assert fleet.scan(allow_mass_retire=True) == 0

    clis, props = fleet.state()
    assert [props[i]["state"] for i in identities] == ["retired"] * 4
    assert not any(row["enabled"] for row in clis.values())
    record = fleet.last_run()
    assert record["outcome"] == "ok"
    assert sorted(record["retired"]) == sorted(identities)
    assert record["errors"] == []


def test_ac01_the_floor_of_three_lets_a_single_entry_project_retire(fleet):
    """1/1 is 100 % and must still retire: the fraction alone would make a
    one-CLI project impossible to clean up (the AC-10/AC-12 fixtures)."""
    fleet.write_registry(["fixture-a"])
    [identity] = _approved_project(fleet, "fixture-a", ["solo_cli"])
    fleet.remove_cli("fixture-a", "scripts/solo_cli.py")

    assert fleet.scan() == 0

    clis, props = fleet.state()
    assert props[identity]["state"] == "retired"
    assert clis["solo_cli"]["enabled"] is False
    assert fleet.last_run()["outcome"] == "ok"


def test_ac01_two_of_four_clears_the_fraction_but_not_the_floor(fleet):
    """50 % >= 30 %, but 2 < 3: both conditions are required, so these retire."""
    fleet.write_registry(["fixture-a"])
    identities = _approved_project(fleet, "fixture-a", ["alpha_cli", "beta_cli",
                                                        "gamma_cli", "delta_cli"])
    fleet.remove_cli("fixture-a", "scripts/alpha_cli.py")
    fleet.remove_cli("fixture-a", "scripts/beta_cli.py")

    assert fleet.scan() == 0

    _clis, props = fleet.state()
    assert props[identities[0]]["state"] == "retired"
    assert props[identities[1]]["state"] == "retired"
    assert props[identities[2]]["state"] == "active"
    assert fleet.last_run()["errors"] == []


def test_ac01_three_of_twelve_clears_the_floor_but_not_the_fraction(fleet):
    """25 % < 30 % with n = 3: the floor alone must not trip the breaker."""
    fleet.write_registry(["fixture-a"])
    names = [f"cli{n:02d}_cli" for n in range(12)]
    identities = _approved_project(fleet, "fixture-a", names)
    for name in names[:3]:
        fleet.remove_cli("fixture-a", f"scripts/{name}.py")

    assert fleet.scan() == 0

    _clis, props = fleet.state()
    assert [props[i]["state"] for i in identities[:3]] == ["retired"] * 3
    assert fleet.last_run()["errors"] == []


def test_ac01_breaker_is_per_project_and_the_other_writes_still_apply(fleet):
    """"applies its other writes": fixture-b's new CLI is proposed in the same
    run that refuses fixture-a's mass retire."""
    fleet.write_registry(["fixture-a", "fixture-b"])
    identities = _approved_project(fleet, "fixture-a", ["alpha_cli", "beta_cli",
                                                        "gamma_cli", "delta_cli"])
    for name in ("alpha_cli", "beta_cli", "gamma_cli", "delta_cli"):
        fleet.remove_cli("fixture-a", f"scripts/{name}.py")
    fleet.write_cli("fixture-b", "scripts/newcomer_cli.py")

    assert fleet.scan() == 0

    _clis, props = fleet.state()
    newcomer = fleet.identity("fixture-b", "scripts/newcomer_cli.py")
    assert props[newcomer]["state"] == "proposed"
    assert [props[i]["state"] for i in identities] == ["active"] * 4
    record = fleet.last_run()
    assert record["outcome"] == "partial"
    assert record["proposed_new"] == [newcomer]
    assert [e["error_class"] for e in record["errors"]] == ["MassRetireBreaker"]


def test_ac01_the_override_flag_reaches_the_breaker_through_argv(fleet):
    """The AC names `autodiscover --allow-mass-retire`, so the flag is pinned
    at the argv seam too: a breaker only an in-process caller can override is
    not the escape hatch the AC describes."""
    from core.cli import main as cli_main
    fleet.write_registry(["fixture-a"])
    identities = _approved_project(fleet, "fixture-a", ["alpha_cli", "beta_cli",
                                                        "gamma_cli", "delta_cli"])
    for name in ("alpha_cli", "beta_cli", "gamma_cli", "delta_cli"):
        fleet.remove_cli("fixture-a", f"scripts/{name}.py")
    argv = ["autodiscover", "--now", "--db", fleet.db,
            "--config", fleet.write_config(), "--audit-log", fleet.audit_log]

    assert cli_main.main(argv) == 0
    assert fleet.last_run()["errors"][0]["error_class"] == "MassRetireBreaker"
    assert [fleet.state()[1][i]["state"] for i in identities] == ["active"] * 4

    assert cli_main.main(argv + ["--allow-mass-retire"]) == 0
    assert fleet.last_run()["errors"] == []
    assert [fleet.state()[1][i]["state"] for i in identities] == ["retired"] * 4


# ---------------------------------------------------------------------------
# AC-02: registry-input guards
# ---------------------------------------------------------------------------

def test_ac02a_a_project_dropped_from_the_registry_keeps_its_entries(fleet):
    fleet.write_registry(["fixture-a", "fixture-b"])
    fleet.write_cli("fixture-a", "scripts/alpha_cli.py")
    [identity] = _approved_project(fleet, "fixture-b", ["beta_cli"])

    fleet.write_registry(["fixture-a"])          # fixture-b dropped
    assert fleet.scan() == 0

    clis, props = fleet.state()
    assert props[identity]["state"] == "active"
    assert clis["beta_cli"]["enabled"] is True
    record = fleet.last_run()
    assert record["retired"] == []
    assert {"cli_identity_or_project": "fixture-b",
            "reason": "project_not_in_registry"} in record["skipped"]


def test_ac02a_an_unlisted_project_is_reported_once_per_run(fleet):
    """Two entries, one skip line: the report is per project, not per entry."""
    fleet.write_registry(["fixture-b"])
    _approved_project(fleet, "fixture-b", ["beta_cli", "gamma_cli"])

    fleet.write_registry(["fixture-a"])
    fleet.write_cli("fixture-a", "scripts/alpha_cli.py")
    assert fleet.scan() == 0

    skipped = [s for s in fleet.last_run()["skipped"]
               if s["reason"] == "project_not_in_registry"]
    assert skipped == [{"cli_identity_or_project": "fixture-b",
                        "reason": "project_not_in_registry"}]


def test_ac02b_an_empty_registry_fails_the_run_before_the_lock(fleet):
    fleet.write_registry(["fixture-a"])
    [identity] = _approved_project(fleet, "fixture-a", ["alpha_cli"])
    before = fleet.state()
    lock_path = fleet.db + ".lock"
    if os.path.exists(lock_path):
        os.unlink(lock_path)

    fleet.write_registry([])                     # heading, no rows
    assert fleet.scan() == 1

    assert fleet.state() == before, "the DB was written despite a failed run"
    assert fleet.state()[1][identity]["state"] == "active"
    # `try_file_lock` opens the lock path with mode "a", which creates it. Its
    # absence is the evidence that the write phase was never entered.
    assert not os.path.exists(lock_path)
    record = fleet.last_run()
    assert record["outcome"] == "failed"
    assert [e["error_class"] for e in record["errors"]] == ["EmptyProjectRegistry"]


def test_ac02b_a_registry_without_the_active_heading_fails_the_run(fleet):
    fleet.write_registry(["fixture-a"], heading="## Side Projects")
    fleet.write_cli("fixture-a", "scripts/alpha_cli.py")

    assert fleet.scan() == 1

    assert fleet.state() == ({}, {})
    assert not os.path.exists(fleet.db), "a failed run created a DB file"
    assert fleet.last_run()["outcome"] == "failed"


# ---------------------------------------------------------------------------
# AC-03: transaction boundaries
# ---------------------------------------------------------------------------

def test_ac03_a_failure_after_the_cli_insert_in_approve_leaves_both_tables(
        fleet, monkeypatch):
    fleet.write_registry(["fixture-a"])
    fleet.write_cli("fixture-a", "scripts/alpha_cli.py")
    assert fleet.scan() == 0
    identity = fleet.identity("fixture-a", "scripts/alpha_cli.py")

    def _boom(*_args, **_kwargs):
        raise RuntimeError("injected after the cli insert")

    monkeypatch.setattr(ad_proposals, "_mark_active", _boom)
    with pytest.raises(RuntimeError, match="injected"):
        fleet.approve(identity)

    clis, props = fleet.state()
    assert clis == {}, "the cli insert committed on its own"
    assert props[identity]["state"] == "proposed"
    assert props[identity]["slug"] is None


@pytest.mark.parametrize("verb", ["approve", "reject", "revoke"])
def test_ac03_a_failing_commit_leaves_no_half_written_review(fleet, monkeypatch, verb):
    """No verb commits before its last write: a commit that raises must leave
    both tables exactly as the verb found them."""
    fleet.write_registry(["fixture-a"])
    fleet.write_cli("fixture-a", "scripts/alpha_cli.py")
    assert fleet.scan() == 0
    identity = fleet.identity("fixture-a", "scripts/alpha_cli.py")
    if verb == "revoke":
        fleet.approve(identity)
    before = fleet.state()

    monkeypatch.setattr(Session, "commit",
                        lambda self: (_ for _ in ()).throw(RuntimeError("no commit")))
    # Only approve takes a slug; the other verbs are (session, identity, now).
    args = (None, 1_700_000_200.0) if verb == "approve" else (1_700_000_200.0,)
    engine = init_db(fleet.db)
    try:
        with get_session(engine) as session:
            with pytest.raises(RuntimeError, match="no commit"):
                getattr(ad_proposals, verb)(session, identity, *args)
    finally:
        engine.dispose()

    assert fleet.state() == before


def test_ac03_a_failed_re_point_leaves_the_old_slug_on_the_old_proposal(
        fleet, monkeypatch):
    """The re-point path writes three things across both tables (clear the old
    proposal's slug, move the row, mark the new proposal active). A failure
    before the commit must leave all three undone, or the old identity loses
    its slug while the row still points at the old path."""
    fleet.write_registry(["fixture-a"])
    fleet.write_cli("fixture-a", "scripts/a/foo_cli.py")
    assert fleet.scan() == 0
    old_identity = fleet.identity("fixture-a", "scripts/a/foo_cli.py")
    fleet.approve(old_identity)
    os.makedirs(os.path.join(fleet.projects_root, "fixture-a", "scripts", "b"))
    os.rename(os.path.join(fleet.projects_root, "fixture-a", "scripts/a/foo_cli.py"),
              os.path.join(fleet.projects_root, "fixture-a", "scripts/b/foo_cli.py"))
    assert fleet.scan() == 0
    before = fleet.state()
    assert before[1][old_identity]["slug"] == "foo_cli"

    monkeypatch.setattr(ad_proposals, "_mark_active",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        fleet.approve(fleet.identity("fixture-a", "scripts/b/foo_cli.py"))

    assert fleet.state() == before


def test_ac03_a_failure_mid_reconcile_leaves_both_tables_unchanged(fleet, monkeypatch):
    fleet.write_registry(["fixture-a"])
    [identity] = _approved_project(fleet, "fixture-a", ["alpha_cli"])
    fleet.write_cli("fixture-a", "scripts/beta_cli.py")
    before = fleet.state()

    def _boom(*_args, **_kwargs):
        raise RuntimeError("injected mid-reconcile")

    # Raises AFTER the loop has added beta_cli's proposal to the session: the
    # retire pass is the last thing reconcile does for a project.
    monkeypatch.setattr(ad_reconcile, "_retire_absent", _boom)
    assert fleet.scan() == 1

    beta = fleet.identity("fixture-a", "scripts/beta_cli.py")
    assert fleet.state() == before, "a half-applied reconcile reached the DB"
    assert beta not in fleet.state()[1]
    assert fleet.state()[1][identity]["state"] == "active"
    record = fleet.last_run()
    assert record["outcome"] == "failed"
    assert [e["error_class"] for e in record["errors"]] == ["RuntimeError"]

    # Non-vacuity: the write really was pending when the failure hit. Without
    # this, a test that detected nothing at all would pass the same way.
    monkeypatch.undo()
    assert fleet.scan() == 0
    assert fleet.state()[1][beta]["state"] == "proposed"


def test_ac03_no_review_record_is_appended_for_a_transaction_that_rolled_back(
        fleet, monkeypatch):
    """The record is appended after the commit, so a verb that never committed
    leaves none — the inverse of the accepted commit-then-crash gap."""
    from core.cli import main as cli_main
    fleet.write_registry(["fixture-a"])
    fleet.write_cli("fixture-a", "scripts/alpha_cli.py")
    assert fleet.scan() == 0
    identity = fleet.identity("fixture-a", "scripts/alpha_cli.py")

    monkeypatch.setattr(ad_proposals, "_mark_active",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        cli_main.main(["proposals", "--approve", identity, "--db", fleet.db,
                       "--audit-log", fleet.audit_log])

    assert fleet.review_records() == []
    assert fleet.state()[0] == {}


# ---------------------------------------------------------------------------
# AC-04: slug continuity on move
# ---------------------------------------------------------------------------

def test_ac04_approving_a_moved_file_re_points_the_row_and_keeps_the_slug(fleet):
    fleet.write_registry(["fixture-a"])
    fleet.write_cli("fixture-a", "scripts/a/foo_cli.py", desc="foo does a thing")
    assert fleet.scan() == 0
    old_identity = fleet.identity("fixture-a", "scripts/a/foo_cli.py")
    assert fleet.approve(old_identity)["slug"] == "foo_cli"

    os.makedirs(os.path.join(fleet.projects_root, "fixture-a", "scripts", "b"))
    os.rename(os.path.join(fleet.projects_root, "fixture-a", "scripts/a/foo_cli.py"),
              os.path.join(fleet.projects_root, "fixture-a", "scripts/b/foo_cli.py"))
    assert fleet.scan() == 0
    new_identity = fleet.identity("fixture-a", "scripts/b/foo_cli.py")

    record = fleet.approve(new_identity)

    assert record["slug"] == "foo_cli"
    assert record["previous_identity"] == old_identity
    clis, props = fleet.state()
    assert list(clis) == ["foo_cli"], "the move created a second cli row"
    assert clis["foo_cli"]["enabled"] is True
    assert clis["foo_cli"]["path"].endswith("scripts/b/foo_cli.py")
    assert json.loads(clis["foo_cli"]["launch_spec"])["script_path"].endswith(
        "scripts/b/foo_cli.py")
    assert props[old_identity] == {"cli_identity": old_identity, "state": "retired",
                                   "slug": None, "project": "fixture-a",
                                   "path": props[old_identity]["path"]}
    assert props[new_identity]["state"] == "active"
    assert props[new_identity]["slug"] == "foo_cli"


def test_ac04_the_review_record_of_a_re_point_carries_previous_identity(fleet):
    from core.cli import main as cli_main
    fleet.write_registry(["fixture-a"])
    fleet.write_cli("fixture-a", "scripts/a/foo_cli.py")
    assert fleet.scan() == 0
    old_identity = fleet.identity("fixture-a", "scripts/a/foo_cli.py")
    assert cli_main.main(["proposals", "--approve", old_identity, "--db", fleet.db,
                          "--audit-log", fleet.audit_log]) == 0

    os.makedirs(os.path.join(fleet.projects_root, "fixture-a", "scripts", "b"))
    os.rename(os.path.join(fleet.projects_root, "fixture-a", "scripts/a/foo_cli.py"),
              os.path.join(fleet.projects_root, "fixture-a", "scripts/b/foo_cli.py"))
    assert fleet.scan() == 0
    new_identity = fleet.identity("fixture-a", "scripts/b/foo_cli.py")

    assert cli_main.main(["proposals", "--approve", new_identity, "--db", fleet.db,
                          "--audit-log", fleet.audit_log]) == 0

    records = fleet.review_records()
    assert [r["action"] for r in records] == ["approve", "approve"]
    assert "previous_identity" not in records[0]
    assert records[1]["previous_identity"] == old_identity
    assert records[1]["slug"] == "foo_cli"


def test_ac04_a_slug_held_by_a_live_row_is_still_refused(fleet):
    """The re-point is the narrow exception, not a general override: a row that
    is still enabled keeps its slug and the approval is refused."""
    fleet.write_registry(["fixture-a", "fixture-b"])
    fleet.write_cli("fixture-a", "scripts/foo_cli.py")
    fleet.write_cli("fixture-b", "scripts/foo_cli.py")
    assert fleet.scan() == 0
    first = fleet.identity("fixture-a", "scripts/foo_cli.py")
    second = fleet.identity("fixture-b", "scripts/foo_cli.py")
    fleet.approve(first)
    before = fleet.state()

    with pytest.raises(ad_proposals.ReviewRefused, match="already belongs to"):
        fleet.approve(second)

    assert fleet.state() == before


def test_ac04_a_slug_held_by_a_hand_registered_row_is_refused(fleet):
    """`source_class != 'autodiscover'` fails the ownership test even when the
    row is disabled: a hand-registered slug is not autodiscover's to re-point."""
    fleet.write_registry(["fixture-a"])
    fleet.write_cli("fixture-a", "scripts/foo_cli.py")
    assert fleet.scan() == 0
    identity = fleet.identity("fixture-a", "scripts/foo_cli.py")
    engine = init_db(fleet.db)
    with get_session(engine) as session:
        session.add(Cli(slug="foo_cli", lang="python", path="/elsewhere/foo_cli.py",
                        source_class="cli_audit", enabled=False))
        session.commit()
    engine.dispose()
    before = fleet.state()

    with pytest.raises(ad_proposals.ReviewRefused, match="already belongs to"):
        fleet.approve(identity)

    assert fleet.state() == before
