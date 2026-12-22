"""US-CLIREG-AUTODISCOVER-04: lifecycle of rejected, removed and renamed entries.

    AC-01  rejection is sticky, and reversible by the operator
    AC-02  a removed CLI retires its entry and disables only an owned row
    AC-03  describe_cli (function, MCP, REST) honours `enabled`
    AC-04  a renamed file retires the old identity and proposes the new one

Every transition is driven through the commands an operator types
(`autodiscover --now`, `proposals --reject/--unreject/--approve`) against a
`--db` and `--audit-log` under `tmp_path`. The agent-facing surfaces are hit
for real: `call_mcp_tool` for MCP and the FastAPI app for REST. Nothing reads
the live `~/projects` tree or the live registry DB.
"""
import json

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from core.catalog.queries import describe_cli
from core.cli.main import main
from core.mcp.server import call_mcp_tool
from core.models import Capability, Cli, CliProposal
from core.server.app import create_app
from core.store.db import get_session, init_db, session_factory

FOO = "fixture-a:scripts/foo_cli.py:app"
BAR = "fixture-a:scripts/bar_cli.py:app"
TOKEN = "lifecycle-test-token"

FOO_SRC = '''"""Do the foo thing."""
import typer

app = typer.Typer(help="foo does a thing")


@app.command()
def run(name: str):
    print(name)


if __name__ == "__main__":
    app()
'''


class Fleet:
    """One fixture project, a project registry, a config, a DB and an audit
    log, all under tmp_path."""

    def __init__(self, tmp_path):
        self.root = tmp_path / "projects"
        self.scripts = self.root / "fixture-a" / "scripts"
        self.scripts.mkdir(parents=True)
        self.source = self.scripts / "foo_cli.py"
        self.source.write_text(FOO_SRC, encoding="utf-8")
        registry = tmp_path / "PROJECT_REGISTRY.md"
        registry.write_text(
            "# Projects\n\n## Active Projects\n\n"
            "| Directory | Purpose |\n| --- | --- |\n| `fixture-a` | fixture |\n",
            encoding="utf-8")
        self.config = str(tmp_path / "config.toml")
        (tmp_path / "config.toml").write_text(
            "[autodiscover]\n"
            f'project_registry = "{registry}"\n'
            f'projects_root = "{self.root}"\n', encoding="utf-8")
        self.db = str(tmp_path / "registry.db")
        self.log = str(tmp_path / "runs.jsonl")

    def run(self) -> dict:
        assert main(["autodiscover", "--now", "--config", self.config,
                     "--db", self.db, "--audit-log", self.log]) == 0
        return self.last_run()

    def review(self, verb: str, identity: str) -> int:
        return main(["proposals", f"--{verb}", identity, "--config", self.config,
                     "--db", self.db, "--audit-log", self.log])

    def last_run(self) -> dict:
        with open(self.log, encoding="utf-8") as fh:
            records = [json.loads(line) for line in fh if line.strip()]
        return [r for r in records if r["kind"] == "run"][-1]

    def state(self, identity: str = FOO) -> str | None:
        with self.session() as session:
            proposal = session.get(CliProposal, identity)
            return proposal.state if proposal else None

    def row(self, slug: str) -> Cli | None:
        with self.session() as session:
            return session.get(Cli, slug)

    def session(self):
        return get_session(init_db(self.db))


@pytest.fixture
def fleet(tmp_path):
    return Fleet(tmp_path)


def _skips(record, identity):
    return [s["reason"] for s in record["skipped"]
            if s["cli_identity_or_project"] == identity]


def _mcp(session, tool, arguments):
    return call_mcp_tool(session, tool, arguments)["content"][0]["json"]


# ---------------------------------------------------------------------------
# AC-01: rejection is sticky, and reversible by the operator
# ---------------------------------------------------------------------------

def test_ac01_rejected_entry_stays_rejected_while_its_source_is_there(fleet):
    fleet.run()
    assert fleet.review("reject", FOO) == 0

    record = fleet.run()

    assert fleet.state() == "rejected"
    assert _skips(record, FOO) == ["previously_rejected"]
    assert FOO not in record["proposed_new"]


def test_ac01_unreject_returns_a_rejected_entry_to_proposed(fleet):
    fleet.run()
    assert fleet.review("reject", FOO) == 0

    assert fleet.review("unreject", FOO) == 0

    assert fleet.state() == "proposed"


def test_ac01_a_rejected_entry_retires_when_its_source_disappears(fleet):
    fleet.run()
    assert fleet.review("reject", FOO) == 0
    fleet.source.unlink()

    record = fleet.run()

    assert fleet.state() == "retired"
    assert FOO in record["retired"]


def test_ac01_an_unsuccessful_scan_does_not_retire_the_rejected_entry(fleet):
    """AC-15: retirement needs a SUCCESSFUL scan of the project."""
    fleet.run()
    assert fleet.review("reject", FOO) == 0
    fleet.source.unlink()
    (fleet.scripts / "broken_cli.py").write_text("def (:\n", encoding="utf-8")

    record = fleet.run()

    assert fleet.state() == "rejected"
    assert record["retired"] == []
    assert [e["project"] for e in record["errors"]] == ["fixture-a"]


# ---------------------------------------------------------------------------
# AC-02: removed CLI
# ---------------------------------------------------------------------------

def _approve_with_capability(fleet):
    """Approve FOO and give its row the capability a backfill would add, so
    the planner has something to route through."""
    fleet.run()
    assert fleet.review("approve", FOO) == 0
    with fleet.session() as session:
        session.add(Capability(cli_slug="foo_cli", input_types="path",
                               output_types="text", side_effect="none"))
        session.commit()


def test_ac02_a_deleted_source_retires_the_entry_and_disables_its_owned_row(fleet):
    """Disabled, not deleted, and the capability rows are kept -- the shape
    scripts/disable_missing_path_rows.py already uses."""
    _approve_with_capability(fleet)
    fleet.source.unlink()

    record = fleet.run()

    assert fleet.state() == "retired"
    assert record["retired"] == [FOO]
    row = fleet.row("foo_cli")
    assert row is not None and row.enabled is False
    with fleet.session() as session:
        assert session.exec(select(Capability).where(
            Capability.cli_slug == "foo_cli")).all()


def test_ac02_a_row_the_job_does_not_own_is_left_as_it_is(fleet):
    """AC-23: another writer took the row over; the entry still retires, the
    row keeps its enabled flag."""
    _approve_with_capability(fleet)
    with fleet.session() as session:
        row = session.get(Cli, "foo_cli")
        row.source_class = "manual-register"
        session.commit()
    fleet.source.unlink()

    record = fleet.run()

    assert fleet.state() == "retired"
    assert FOO in record["retired"]
    row = fleet.row("foo_cli")
    assert row.enabled is True and row.source_class == "manual-register"


def test_ac02_a_disabled_row_leaves_search_rest_planner_and_describe(fleet):
    _approve_with_capability(fleet)
    engine = init_db(fleet.db)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    plan_args = {"goal_inputs": ["path"], "goal_outputs": ["text"]}
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("A2A_BEARER_TOKEN", TOKEN)
        with TestClient(create_app(session_factory(engine))) as client, \
                get_session(engine) as session:
            assert [r["slug"] for r in _mcp(session, "search_cli_catalog",
                                            {"query": ""})] == ["foo_cli"]
            assert _mcp(session, "plan_cli_chain", plan_args)
            assert [r["slug"] for r in client.get("/clis", headers=auth).json()] \
                == ["foo_cli"]

            fleet.source.unlink()
            fleet.run()
            session.expire_all()

            assert _mcp(session, "search_cli_catalog", {"query": ""}) == []
            assert _mcp(session, "plan_cli_chain", plan_args) == []
            assert describe_cli(session, "foo_cli") is None
            assert client.get("/clis", headers=auth).json() == []
    engine.dispose()


def test_ac02_a_proposed_entry_retires_when_its_source_disappears(fleet):
    fleet.run()
    fleet.source.unlink()

    record = fleet.run()

    assert fleet.state() == "retired"
    assert FOO in record["retired"]


def test_ac02_a_reappearing_source_re_proposes_and_re_approval_reuses_the_row(fleet):
    _approve_with_capability(fleet)
    fleet.source.unlink()
    fleet.run()
    assert fleet.state() == "retired"

    fleet.source.write_text(FOO_SRC, encoding="utf-8")
    record = fleet.run()
    assert fleet.state() == "proposed"
    assert FOO in record["proposed_new"]
    assert fleet.row("foo_cli").enabled is False   # re-review, not re-activation

    assert fleet.review("approve", FOO) == 0

    with fleet.session() as session:
        rows = session.exec(select(Cli)).all()
        assert [(r.slug, r.enabled) for r in rows] == [("foo_cli", True)]
    assert fleet.state() == "active"


# ---------------------------------------------------------------------------
# AC-03: describe_cli honours `enabled`
# ---------------------------------------------------------------------------

def _live_and_dead(db):
    db.add(Cli(slug="live", lang="python", launch_spec='{"kind": "python_module"}'))
    db.add(Cli(slug="dead", lang="python", enabled=False,
               launch_spec='{"kind": "python_module"}'))
    db.commit()


def test_ac03_describe_cli_returns_null_for_a_disabled_row(db):
    """hermes-adapter's `_resolve_command` resolves launch specs only through
    describe_cli(include_launch_spec=True), so this is what makes a disabled
    row unresolvable for execution."""
    _live_and_dead(db)

    assert describe_cli(db, "live", include_launch_spec=True)["launch_spec"]
    assert describe_cli(db, "dead") is None
    assert describe_cli(db, "dead", include_launch_spec=True) is None


def test_ac03_mcp_describe_cli_returns_null_for_a_disabled_row(db):
    _live_and_dead(db)

    assert _mcp(db, "describe_cli", {"slug": "live"})["slug"] == "live"
    assert _mcp(db, "describe_cli",
                {"slug": "dead", "include_launch_spec": True}) is None


def test_ac03_rest_describe_returns_null_for_a_disabled_row(db, app_session_factory,
                                                            monkeypatch):
    monkeypatch.setenv("A2A_BEARER_TOKEN", TOKEN)
    _live_and_dead(db)
    auth = {"Authorization": f"Bearer {TOKEN}"}

    with TestClient(create_app(app_session_factory)) as client:
        live = client.get("/clis/live", headers=auth)
        dead = client.get("/clis/dead", headers=auth)

    assert live.json()["slug"] == "live"
    assert dead.status_code == 200 and dead.json() is None


# ---------------------------------------------------------------------------
# AC-04: renamed CLI
# ---------------------------------------------------------------------------

def test_ac04_a_rename_retires_the_old_identity_and_proposes_the_new_one(fleet):
    fleet.run()
    assert fleet.review("approve", FOO) == 0
    fleet.source.rename(fleet.scripts / "bar_cli.py")

    record = fleet.run()

    assert fleet.state(FOO) == "retired"
    assert record["retired"] == [FOO]
    assert fleet.state(BAR) == "proposed"
    assert record["proposed_new"] == [BAR]
    assert fleet.row("foo_cli").enabled is False
    assert fleet.row("bar_cli") is None


def test_ac04_the_renamed_entry_stays_proposed_until_it_is_re_approved(fleet):
    fleet.run()
    assert fleet.review("approve", FOO) == 0
    fleet.source.rename(fleet.scripts / "bar_cli.py")
    fleet.run()

    fleet.run()   # a further scan does not activate it on its own
    assert fleet.state(BAR) == "proposed"
    with fleet.session() as session:
        assert describe_cli(session, "bar_cli") is None

    assert fleet.review("approve", BAR) == 0

    assert fleet.state(BAR) == "active"
    with fleet.session() as session:
        assert describe_cli(session, "bar_cli")["slug"] == "bar_cli"
        assert describe_cli(session, "foo_cli") is None
