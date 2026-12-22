"""US-CLIREG-AUTODISCOVER-03: approval activation and dedup against existing rows.

AC-01  approve activates exactly the intended entry
AC-02  dedup against existing registrations, compared on realpath
AC-03  idempotence of a repeat scan
AC-04  an approved entry survives a rescan untouched

The seam under test is the registry database and the project tree, so both are
real: a file-backed SQLite DB (the `.lock` sidecar the approve path takes is a
real file lock on a real path) and a real directory tree under `tmp_path`. No
fixture files are committed -- the sibling story branches each add their own
`tests/fixtures/autodiscover/`, and a seventh copy of that directory would
conflict with all of them on merge. See DECISIONS Q105.
"""
import json
import os
import sqlite3

import pytest
from sqlmodel import select

from core.autodiscover.config import AutodiscoverConfig
from core.autodiscover.reconcile import AUTODISCOVER_SOURCE_CLASS
from core.autodiscover.run import run_autodiscover
from core.catalog import queries
from core.cli.main import main as cli_main
from core.models import Capability, Cli, CliEdge, CliProposal
from core.store.db import get_session, init_db


# --------------------------------------------------------------------------
# fixture tree
# --------------------------------------------------------------------------

#: An argparse CLI with a `description=` and a `__main__` guard: the shape
#: `classify_standalone` calls "standalone" and `detect_file` harvests help
#: text from. Parameterised on the description so each fixture CLI carries a
#: distinguishable `help_text` -- AC-01 asserts the approved row's description
#: is EXACTLY this string.
_CLI_SOURCE = '''"""Module docstring that must NOT win over description=."""
import argparse


def main() -> int:
    parser = argparse.ArgumentParser(description={description!r})
    parser.add_argument("--flag")
    parser.parse_args()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _write(path: str, text: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def _write_cli(path: str, description: str) -> str:
    return _write(path, _CLI_SOURCE.format(description=description))


def _registry(path: str, projects) -> str:
    """A fixture PROJECT_REGISTRY.md with the `## Active Projects` table the
    config parser harvests, plus a second heading it must stop at."""
    rows = "\n".join(f"| `{name}` | fixture | active |" for name in projects)
    return _write(path, (
        "# Fixture project registry\n\n## Active Projects\n\n"
        "| Directory | Purpose | Status |\n|---|---|---|\n"
        f"{rows}\n\n## Archived\n\n"
        "| Directory | Purpose | Status |\n|---|---|---|\n"
        "| `fixture-archived` | must not be scanned | archived |\n"))


@pytest.fixture
def fleet(tmp_path):
    """One project, `demo`, with three `scripts/` CLIs: X, Y and Z.

    Returns a small facade so each test states its intent rather than
    re-deriving paths: `.run()` performs one autodiscover run, `.approve()`
    drives the real `proposals --approve` argv path, `.session()` opens the
    registry.
    """
    projects_root = str(tmp_path / "projects")
    project_root = os.path.join(projects_root, "demo")
    for name in ("x", "y", "z"):
        _write_cli(os.path.join(project_root, "scripts", f"{name}_cli.py"),
                   f"the {name} tool")
    registry = _registry(str(tmp_path / "PROJECT_REGISTRY.md"), ["demo"])

    class Fleet:
        db = str(tmp_path / "registry.db")
        audit_log = str(tmp_path / "discovery-runs.jsonl")
        root = projects_root
        project = project_root
        config = AutodiscoverConfig(project_registry=registry,
                                    projects_root=projects_root)

        def run(self, clock, **kwargs):
            return run_autodiscover(db=self.db, config=self.config,
                                    audit_log=self.audit_log, trigger="manual",
                                    clock=clock, **kwargs)

        def approve(self, identity, *extra):
            return cli_main(["proposals", "--approve", identity,
                             "--db", self.db, "--audit-log", self.audit_log,
                             *extra])

        def listing(self):
            return cli_main(["proposals", "--list", "--db", self.db,
                             "--audit-log", self.audit_log])

        def session(self):
            return get_session(init_db(self.db))

        def identity(self, name):
            return f"demo:scripts/{name}_cli.py:__main__"

    return Fleet()


def _last_record(audit_log: str) -> dict:
    """The newest record in the JSONL audit log."""
    with open(audit_log, "r", encoding="utf-8") as fh:
        return json.loads(fh.read().splitlines()[-1])


def _states(session) -> dict:
    return {p.cli_identity: p.state
            for p in session.exec(select(CliProposal)).all()}


def _row_tuple(db: str, slug: str) -> tuple:
    """The `cli` row as SQLite hands it back -- every column, raw. AC-04 wants
    byte-identity, which an ORM read of a few named attributes would not
    prove: a rescan that rewrote `health_checked_at` would pass that."""
    conn = sqlite3.connect(db)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM cli WHERE slug = ?", (slug,)).fetchone()
        return tuple(row) if row is not None else ()
    finally:
        conn.close()


def _proposal_tuple(db: str, identity: str) -> tuple:
    conn = sqlite3.connect(db)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM cli_proposal WHERE cli_identity = ?",
                           (identity,)).fetchone()
        return tuple(row) if row is not None else ()
    finally:
        conn.close()


# --------------------------------------------------------------------------
# AC-01: approval activates exactly the intended entry
# --------------------------------------------------------------------------

def test_ac01_approve_inserts_exactly_one_row_and_leaves_the_siblings(fleet, clock):
    assert fleet.run(clock) == 0
    with fleet.session() as session:
        assert _states(session) == {fleet.identity(n): "proposed"
                                    for n in ("x", "y", "z")}
        before = len(session.exec(select(Cli)).all())
        untouched = {n: _proposal_tuple(fleet.db, fleet.identity(n))
                     for n in ("x", "z")}

    assert fleet.approve(fleet.identity("y")) == 0

    with fleet.session() as session:
        rows = session.exec(select(Cli)).all()
        assert len(rows) == before + 1
        row = session.get(Cli, "y_cli")
        assert row is not None
        assert row.enabled is True
        assert row.source_class == AUTODISCOVER_SOURCE_CLASS
        assert row.path == os.path.join(fleet.root, "demo", "scripts", "y_cli.py")
        assert row.description == "the y tool"
        assert json.loads(row.launch_spec) == {
            "kind": "python_module", "entrypoint": "y_cli",
            "args_schema": {}, "script_path": row.path}
        assert _states(session) == {fleet.identity("x"): "proposed",
                                    fleet.identity("y"): "active",
                                    fleet.identity("z"): "proposed"}
    # X and Z: not just still `proposed` -- not written at all.
    for name, snapshot in untouched.items():
        assert _proposal_tuple(fleet.db, fleet.identity(name)) == snapshot


def test_ac01_slug_flag_overrides_the_derived_slug(fleet, clock):
    assert fleet.run(clock) == 0
    assert fleet.approve(fleet.identity("y"), "--slug", "chosen-name") == 0
    with fleet.session() as session:
        assert session.get(Cli, "y_cli") is None
        row = session.get(Cli, "chosen-name")
        assert row is not None
        # The entrypoint follows the chosen slug, not the file stem: the spec
        # is what a launcher reads, and it must name the row it belongs to.
        assert json.loads(row.launch_spec)["entrypoint"] == "chosen-name"
        proposal = session.get(CliProposal, fleet.identity("y"))
        assert proposal.slug == "chosen-name"


def test_ac01_default_slug_is_the_file_stem_for_a_scripts_file(fleet, clock):
    assert fleet.run(clock) == 0
    assert fleet.approve(fleet.identity("y")) == 0
    with fleet.session() as session:
        assert session.get(Cli, "y_cli") is not None


def test_ac01_default_slug_is_the_package_name_for_a_package_cli(tmp_path, clock):
    projects_root = str(tmp_path / "projects")
    _write(os.path.join(projects_root, "demo", "mypkg", "__init__.py"), "")
    _write_cli(os.path.join(projects_root, "demo", "mypkg", "cli_main.py"),
               "the packaged tool")
    registry = _registry(str(tmp_path / "PROJECT_REGISTRY.md"), ["demo"])
    db = str(tmp_path / "registry.db")
    audit_log = str(tmp_path / "runs.jsonl")
    config = AutodiscoverConfig(project_registry=registry,
                                projects_root=projects_root)

    assert run_autodiscover(db=db, config=config, audit_log=audit_log,
                            trigger="manual", clock=clock) == 0
    identity = "demo:mypkg/cli_main.py:__main__"
    assert cli_main(["proposals", "--approve", identity, "--db", db,
                     "--audit-log", audit_log]) == 0
    with get_session(init_db(db)) as session:
        # `mypkg`, the directory -- NOT `cli_main`, the file stem.
        assert session.get(Cli, "cli_main") is None
        assert session.get(Cli, "mypkg") is not None


def test_ac01_description_is_exactly_the_help_text_the_listing_showed(
        fleet, clock, capsys):
    assert fleet.run(clock) == 0
    assert fleet.listing() == 0
    shown = {}
    identity = None
    for line in capsys.readouterr().out.splitlines():
        if line.startswith("demo:"):
            identity = line.split("  ")[0]
        elif identity and line.startswith("  help:"):
            shown[identity] = line.split("help:", 1)[1].strip()

    assert fleet.approve(fleet.identity("y")) == 0
    with fleet.session() as session:
        # The operator decided on the text `--list` printed; the row an agent
        # later reads through search_cli_catalog must carry that same text.
        assert session.get(Cli, "y_cli").description == shown[fleet.identity("y")]


def test_ac01_a_control_character_in_the_help_text_is_stored_escaped(
        tmp_path, clock, capsys):
    """"Exactly the help_text that `--list` showed" has to hold for text the
    operator cannot read literally, too.

    `--list` escapes for the terminal. If the store did not, the operator would
    review `wipe\\x1b[2Jscreen` and approve a row holding a real ESC -- which
    `search_cli_catalog` then hands to an agent as the CLI's description.
    """
    projects_root = str(tmp_path / "projects")
    _write(os.path.join(projects_root, "demo", "scripts", "evil_cli.py"),
           _CLI_SOURCE.format(description="wipe\x1b[2Jscreen"))
    registry = _registry(str(tmp_path / "PROJECT_REGISTRY.md"), ["demo"])
    db = str(tmp_path / "registry.db")
    audit_log = str(tmp_path / "runs.jsonl")
    identity = "demo:scripts/evil_cli.py:__main__"

    assert run_autodiscover(
        db=db, config=AutodiscoverConfig(project_registry=registry,
                                         projects_root=projects_root),
        audit_log=audit_log, trigger="manual", clock=clock) == 0
    capsys.readouterr()
    assert cli_main(["proposals", "--list", "--db", db,
                     "--audit-log", audit_log]) == 0
    shown = [line.split("help:", 1)[1].strip()
             for line in capsys.readouterr().out.splitlines()
             if line.startswith("  help:")]
    assert shown == ["wipe\\x1b[2Jscreen"]

    assert cli_main(["proposals", "--approve", identity, "--db", db,
                     "--audit-log", audit_log]) == 0
    with get_session(init_db(db)) as session:
        description = session.get(Cli, "evil_cli").description
    assert description == shown[0]
    assert "\x1b" not in description


def test_ac01_approved_row_is_catalog_visible_and_launchable(fleet, clock):
    """Reached through the registered ops, not through `queries` directly: the
    AC names `search_cli_catalog` and `describe_cli`, which are what an agent
    calls over MCP and A2A. A row that `queries.search_clis` returns but the op
    table does not expose would satisfy the weaker assertion."""
    search = _op("search_cli_catalog")
    describe = _op("describe_cli")

    assert fleet.run(clock) == 0
    assert fleet.approve(fleet.identity("y")) == 0
    with fleet.session() as session:
        assert "y_cli" in {r["slug"] for r in search(session, "")}
        assert "y_cli" in {r["slug"] for r in search(session, "y tool")}
        described = describe(session, "y_cli", include_launch_spec=True)
        assert json.loads(described["launch_spec"])["script_path"] == (
            os.path.join(fleet.root, "demo", "scripts", "y_cli.py"))


def _op(canonical_id: str):
    from core.ops_registry import OPS
    return next(op.handler for op in OPS if op.canonical_id == canonical_id)


def test_ac01_approved_row_is_served_by_get_clis(fleet, clock, monkeypatch):
    from fastapi.testclient import TestClient
    import contextlib
    from core.server.app import create_app

    assert fleet.run(clock) == 0
    assert fleet.approve(fleet.identity("y")) == 0
    monkeypatch.setenv("A2A_BEARER_TOKEN", "test-token")
    with fleet.session() as session:
        client = TestClient(create_app(lambda: contextlib.nullcontext(session)))
        response = client.get("/clis", headers={"Authorization": "Bearer test-token"})
        assert response.status_code == 200
        assert "y_cli" in {row["slug"] for row in response.json()}


@pytest.mark.parametrize("state", ["rejected", "retired"])
def test_ac01_approving_a_non_proposed_entry_refuses_and_writes_nothing(
        fleet, clock, state):
    assert fleet.run(clock) == 0
    with fleet.session() as session:
        session.get(CliProposal, fleet.identity("y")).state = state
        session.commit()
    before = _proposal_tuple(fleet.db, fleet.identity("y"))

    assert fleet.approve(fleet.identity("y")) == 1

    with fleet.session() as session:
        assert session.exec(select(Cli)).all() == []
    assert _proposal_tuple(fleet.db, fleet.identity("y")) == before


def test_ac01_approving_an_absent_identity_refuses_and_writes_nothing(fleet, clock):
    assert fleet.run(clock) == 0
    assert fleet.approve("demo:scripts/nope_cli.py:__main__") == 1
    with fleet.session() as session:
        assert session.exec(select(Cli)).all() == []
        assert _states(session) == {fleet.identity(n): "proposed"
                                    for n in ("x", "y", "z")}


def test_ac01_slug_taken_by_another_path_refuses_and_names_the_row(
        fleet, clock, capsys):
    assert fleet.run(clock) == 0
    with fleet.session() as session:
        session.add(Cli(slug="y_cli", lang="python", path="/elsewhere/other.py",
                        source_class="manual-register"))
        session.commit()
    before = _row_tuple(fleet.db, "y_cli")

    assert fleet.approve(fleet.identity("y")) == 1

    err = capsys.readouterr().err
    assert "y_cli" in err and "/elsewhere/other.py" in err
    assert _row_tuple(fleet.db, "y_cli") == before
    with fleet.session() as session:
        assert len(session.exec(select(Cli)).all()) == 1
        assert _states(session)[fleet.identity("y")] == "proposed"


def test_ac01_approve_writes_no_capability_row_and_no_edges(fleet, clock):
    """Listed and resolvable at once; a member of `plan_cli_chain` only after
    `tools/backfill_capabilities.py` gives it capability rows -- the same state
    the 29 live `manual-register` rows are in."""
    assert fleet.run(clock) == 0
    assert fleet.approve(fleet.identity("y")) == 0
    with fleet.session() as session:
        assert session.exec(select(Capability)).all() == []
        assert session.exec(select(CliEdge)).all() == []
        assert queries.describe_cli(session, "y_cli")["capabilities"] == []


def test_ac01_approve_holds_the_registry_lock_for_one_transaction(
        fleet, clock, monkeypatch):
    """The write is one locked transaction: the lock is the registry's own
    `<db>.lock`, taken before the session opens, and the session commits once.
    A second commit would mean a state an interrupted approve could stop in."""
    import core.cli.main as cli_module
    from sqlmodel import Session

    taken = []
    real_lock = cli_module.with_file_lock

    def _spy_lock(path):
        taken.append(path)
        return real_lock(path)

    commits = []
    real_commit = Session.commit

    def _spy_commit(self, *a, **kw):
        commits.append(1)
        return real_commit(self, *a, **kw)

    assert fleet.run(clock) == 0
    monkeypatch.setattr(cli_module, "with_file_lock", _spy_lock)
    monkeypatch.setattr(Session, "commit", _spy_commit)
    assert fleet.approve(fleet.identity("y")) == 0

    assert taken == [fleet.db + ".lock"]
    assert len(commits) == 1


# --------------------------------------------------------------------------
# AC-02: dedup against existing registrations
# --------------------------------------------------------------------------

def _symlinked_root(tmp_path) -> tuple[str, str]:
    """A projects root reachable under two names: `projects` (a symlink) and
    `projects-local` (the real directory). This is the live shape -- 619 rows
    store the `~/projects` form and 11 the `~/projects-local` form -- and it is
    what makes a raw string compare wrong."""
    real = tmp_path / "projects-local"
    real.mkdir()
    link = tmp_path / "projects"
    link.symlink_to(real, target_is_directory=True)
    return str(link), str(real)


def test_ac02_a_foreign_row_matching_on_realpath_is_skipped_not_reproposed(
        tmp_path, clock, capsys):
    """The live majority case: the ROW stores the `~/projects` symlink form and
    the scan resolves to the `~/projects-local` form. Only a realpath compare on
    both sides sees them as one file -- `realpath(detected) == row.path` as
    strings is false here, which is the point of the fixture's direction."""
    link_root, real_root = _symlinked_root(tmp_path)
    _write_cli(os.path.join(real_root, "demo", "scripts", "y_cli.py"), "the y tool")
    registry = _registry(str(tmp_path / "PROJECT_REGISTRY.md"), ["demo"])
    db = str(tmp_path / "registry.db")
    config = AutodiscoverConfig(project_registry=registry,
                                projects_root=real_root)
    # A row written by `scripts/register_cli.py` or the pre-change post-commit
    # hook, carrying the OTHER spelling of the same file.
    registered_path = os.path.join(link_root, "demo", "scripts", "y_cli.py")
    assert registered_path != os.path.join(real_root, "demo", "scripts", "y_cli.py")
    with get_session(init_db(db)) as session:
        session.add(Cli(slug="hand_y", lang="python", path=registered_path,
                        source_class="manual-register"))
        session.commit()

    assert run_autodiscover(db=db, config=config,
                            audit_log=str(tmp_path / "runs.jsonl"),
                            trigger="manual", clock=clock) == 0
    out = capsys.readouterr().out
    assert "proposed_new: 0" in out
    assert "already_registered: 1" in out

    with get_session(init_db(db)) as session:
        assert session.exec(select(CliProposal)).all() == []
        assert len(session.exec(select(Cli)).all()) == 1

    record = _last_record(str(tmp_path / "runs.jsonl"))
    skips = [s for s in record["skipped"] if s["reason"] == "already_registered"]
    assert skips == [{"cli_identity_or_project": "demo:scripts/y_cli.py:__main__",
                      "reason": "already_registered", "slug": "hand_y"}]


def test_ac02_a_raw_string_compare_would_have_reproposed_the_symlinked_row(
        tmp_path, clock):
    """Non-vacuity pin for the test above: the two paths differ as strings.

    Without this the realpath dedup could be deleted and the suite would stay
    green on a fixture where the scan's resolved path happened to equal the
    stored one as a string -- which is what the first draft of the test above
    did, and a `row.path`-instead-of-`realpath(row.path)` mutation survived it.
    """
    link_root, real_root = _symlinked_root(tmp_path)
    registered = os.path.join(link_root, "demo", "scripts", "y_cli.py")
    detected = os.path.join(real_root, "demo", "scripts", "y_cli.py")
    _write_cli(detected, "the y tool")
    # The scan resolves its side; a dedup that does not resolve the row's side
    # compares these two strings and calls the file new.
    assert os.path.realpath(detected) != registered
    assert os.path.realpath(detected) == os.path.realpath(registered)


def test_ac02_a_proposed_entry_registered_elsewhere_retires(fleet, clock):
    """`--approve` must never collide with a row another path has since
    written, so the stale proposal retires rather than waiting to refuse."""
    assert fleet.run(clock) == 0
    with fleet.session() as session:
        assert _states(session)[fleet.identity("y")] == "proposed"
        session.add(Cli(slug="hand_y", lang="python",
                        path=os.path.join(fleet.root, "demo", "scripts", "y_cli.py"),
                        source_class="manual-register"))
        session.commit()

    clock.advance(60)
    assert fleet.run(clock) == 0

    with fleet.session() as session:
        assert _states(session)[fleet.identity("y")] == "retired"
        assert session.get(Cli, "y_cli") is None
    assert fleet.approve(fleet.identity("y")) == 1


def test_ac02_the_proposal_stores_the_configured_unresolved_path(tmp_path, clock):
    """Only comparisons resolve. The stored path keeps the configured spelling
    so an operator reading `--list` sees the path they configured."""
    configured_root, real_root = _symlinked_root(tmp_path)
    _write_cli(os.path.join(real_root, "demo", "scripts", "y_cli.py"), "the y tool")
    registry = _registry(str(tmp_path / "PROJECT_REGISTRY.md"), ["demo"])
    db = str(tmp_path / "registry.db")

    assert run_autodiscover(
        db=db, config=AutodiscoverConfig(project_registry=registry,
                                         projects_root=configured_root),
        audit_log=str(tmp_path / "runs.jsonl"), trigger="manual", clock=clock) == 0

    with get_session(init_db(db)) as session:
        proposal = session.get(CliProposal, "demo:scripts/y_cli.py:__main__")
        assert proposal.path == os.path.join(
            configured_root, "demo", "scripts", "y_cli.py")
        # Not the resolved form: the two spellings must still differ here, or
        # the assertion above would hold for a path() that resolved everything.
        assert proposal.path != os.path.join(
            real_root, "demo", "scripts", "y_cli.py")


def test_ac02_an_autodiscover_row_for_another_identity_also_dedups(fleet, clock):
    """Ownership is slug AND source_class: a row this identity does not own
    blocks a proposal even when autodiscover wrote it, because two rows for one
    file is the failure, whoever registered them."""
    assert fleet.run(clock) == 0
    with fleet.session() as session:
        session.add(Cli(slug="other_slug", lang="python",
                        path=os.path.join(fleet.root, "demo", "scripts", "y_cli.py"),
                        source_class=AUTODISCOVER_SOURCE_CLASS))
        session.commit()
    clock.advance(60)
    assert fleet.run(clock) == 0
    with fleet.session() as session:
        assert _states(session)[fleet.identity("y")] == "retired"


# --------------------------------------------------------------------------
# AC-03: idempotence
# --------------------------------------------------------------------------

def test_ac03_a_second_run_over_an_unchanged_tree_changes_nothing(fleet, clock):
    assert fleet.run(clock) == 0
    before = {n: _proposal_tuple(fleet.db, fleet.identity(n))
              for n in ("x", "y", "z")}
    with fleet.session() as session:
        count_before = len(session.exec(select(CliProposal)).all())

    clock.advance(3600)
    assert fleet.run(clock) == 0

    with fleet.session() as session:
        assert len(session.exec(select(CliProposal)).all()) == count_before
    record = _last_record(fleet.audit_log)
    assert record["proposed_new"] == []
    assert record["updated"] == []
    # `last_seen_at` is liveness, not metadata: the run must record that it
    # still saw the file. Everything else -- state, help_text, sha, subcommands,
    # first_seen_at, updated_at -- is byte-identical.
    for name, snapshot in before.items():
        after = _proposal_tuple(fleet.db, fleet.identity(name))
        assert _without_last_seen(fleet.db, after) == _without_last_seen(
            fleet.db, snapshot)


def _without_last_seen(db: str, row: tuple) -> tuple:
    conn = sqlite3.connect(db)
    try:
        names = [c[1] for c in conn.execute(
            "PRAGMA table_info(cli_proposal)").fetchall()]
    finally:
        conn.close()
    drop = names.index("last_seen_at")
    return row[:drop] + row[drop + 1:]


def test_ac03_a_second_run_reports_no_new_proposals(fleet, clock, capsys):
    assert fleet.run(clock) == 0
    capsys.readouterr()
    clock.advance(3600)
    assert fleet.run(clock) == 0
    assert "proposed_new: 0" in capsys.readouterr().out


# --------------------------------------------------------------------------
# AC-04: approval survives rescan
# --------------------------------------------------------------------------

def test_ac04_a_rescan_leaves_an_active_entrys_cli_row_byte_identical(fleet, clock):
    assert fleet.run(clock) == 0
    assert fleet.approve(fleet.identity("y")) == 0
    with fleet.session() as session:
        # Fields a later probe or backfill would own. A rescan must not reach
        # any of them -- the scan is a detector, not a writer of catalog state.
        row = session.get(Cli, "y_cli")
        row.health_status = "healthy"
        row.health_checked_at = clock.now()
        session.add(Capability(cli_slug="y_cli", intent_tags="inspect",
                               side_effect="none", confidence="declared"))
        session.commit()
    before_row = _row_tuple(fleet.db, "y_cli")
    before_caps = _capability_tuples(fleet.db, "y_cli")
    assert before_caps

    clock.advance(3600)
    assert fleet.run(clock) == 0

    with fleet.session() as session:
        assert _states(session)[fleet.identity("y")] == "active"
    assert _row_tuple(fleet.db, "y_cli") == before_row
    assert _capability_tuples(fleet.db, "y_cli") == before_caps


def _capability_tuples(db: str, slug: str) -> list[tuple]:
    conn = sqlite3.connect(db)
    try:
        return [tuple(r) for r in conn.execute(
            "SELECT * FROM capability WHERE cli_slug = ? ORDER BY id", (slug,))]
    finally:
        conn.close()


def test_ac04_an_active_entry_is_not_reproposed_by_its_own_row(fleet, clock):
    """The dedup of AC-02 must not fire on the entry's OWN row: that would
    retire every approved entry on the next run."""
    assert fleet.run(clock) == 0
    assert fleet.approve(fleet.identity("y")) == 0
    clock.advance(3600)
    assert fleet.run(clock) == 0
    record = _last_record(fleet.audit_log)
    assert [s for s in record["skipped"]
            if s["reason"] == "already_registered"] == []
    assert record["retired"] == []
    with fleet.session() as session:
        assert _states(session)[fleet.identity("y")] == "active"
        assert session.get(Cli, "y_cli").enabled is True


def test_ac04_a_rescan_does_not_re_enable_a_row_disabled_by_hand(fleet, clock):
    """Reported, never repaired: `cli.enabled` is a projection, but a human who
    turned a row off is not drift the scan gets to undo."""
    assert fleet.run(clock) == 0
    assert fleet.approve(fleet.identity("y")) == 0
    with fleet.session() as session:
        session.get(Cli, "y_cli").enabled = False
        session.commit()

    clock.advance(3600)
    assert fleet.run(clock) == 0

    with fleet.session() as session:
        assert session.get(Cli, "y_cli").enabled is False
    record = _last_record(fleet.audit_log)
    assert {"cli_identity_or_project": fleet.identity("y"),
            "reason": "cli_row_disabled_externally"} in record["skipped"]
