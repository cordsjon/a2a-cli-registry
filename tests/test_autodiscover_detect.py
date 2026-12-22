"""US-CLIREG-AUTODISCOVER-02 — detection, scan scope, invisibility, verb surface.

Four acceptance criteria, one file, because the story's verify line names one
file:

  AC-01  detection is an AST parse and nothing else: no import, no subprocess
  AC-02  only registry-listed projects are scanned, and nothing outside a
         project root is read or descended
  AC-03  a proposal is invisible to every agent-facing surface until approved
  AC-04  the review verbs exist only on the operator console command

Fixtures are written into `tmp_path` rather than committed under
`tests/fixtures/`: a committed tree would be shared with the eight sibling
story branches of this epic, and the detection cases each story needs differ.
Writing them here also makes the "never imported" proof cheap — the sentinel a
module-level statement would create has nowhere to hide in a fresh tmp dir.
"""
import json
import os
import sqlite3
import subprocess
import sys

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine, select

from core.autodiscover import proposals as ad_proposals
from core.autodiscover.scan import candidates, scan_project
from core.catalog import queries
from core.cli.main import main
from core.mcp.http import mcp_tool_names
from core.models import Cli, CliProposal
from core.ops_registry import OPS
from core.prober.prober import probe_fleet
from core.prober.smoke import smoke_rows
from core.prober.standalone import classify_standalone
from core.server.a2a import _BY_SKILL
from core.server.app import create_app
from core.store.db import init_db

# --------------------------------------------------------------------------
# Fixture sources. Each one is a detection case named in AC-01.
# --------------------------------------------------------------------------

#: typer group bound at module level, run under a __main__ guard -- AND a
#: module-level side effect. The sentinel is the whole point: if detection
#: ever imports a candidate instead of parsing it, this file writes a file and
#: the assertion that it does not exist fails.
FOO_CLI = '''\
"""Foo module docstring, not used because the Typer help= wins."""
import os
import typer

app = typer.Typer(help="Foo tool")

open(os.path.join(os.path.dirname(__file__), ".imported-sentinel"), "w").close()


@app.command()
def run(name: str) -> None:
    """Run it."""


if __name__ == "__main__":
    app()
'''

#: Module-level Typer, no __main__ guard: the mounted sub-app shape. Not a
#: standalone CLI, so not a proposal.
SUB_CLI = '''\
import typer

app = typer.Typer()


@app.command()
def helper() -> None:
    pass
'''

#: __main__ guard but nothing that could answer --help: classify_standalone
#: calls this no_parser, and a row no launcher can reach is not a proposal.
NOPARSE_CLI = '''\
def work():
    return 1


if __name__ == "__main__":
    work()
'''

#: click group: the command group is the DECORATED FUNCTION's name, not a
#: variable the constructor was assigned to.
GRP_CLI = '''\
import click


@click.group()
def cli():
    """Grp tool."""


if __name__ == "__main__":
    cli()
'''

#: argparse under a guard, no typer and no click: command group __main__,
#: help_text from description=, subcommands from add_parser().
ARG_CLI = '''\
"""Arg module docstring, outranked by description=."""
import argparse

if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Arg tool")
    sub = p.add_subparsers()
    sub.add_parser("one")
    sub.add_parser("two")
    p.parse_args()
'''

#: argparse at module level with NO guard: classify_standalone says standalone
#: (it would run on execution), but nothing guards it, so it is skipped.
NOMAIN_CLI = '''\
import argparse

p = argparse.ArgumentParser(description="No main")
p.parse_args()
'''

#: No description=, so help_text falls back to the module docstring's first
#: paragraph -- register_cli.py's rule.
DOC_CLI = '''\
"""Doc tool first paragraph.

Second paragraph, dropped.
"""
import argparse

if __name__ == "__main__":
    argparse.ArgumentParser().parse_args()
'''

#: Neither description= nor a docstring: help_text is empty, not invented.
BARE_CLI = '''\
import argparse

if __name__ == "__main__":
    argparse.ArgumentParser().parse_args()
'''

#: A scripts/ file whose stem starts with "cli": its default slug is the stem,
#: never the "scripts" directory (the live 00_Governance has exactly this file).
ADOPTION_CLI = '''\
"""Adoption audit."""
import argparse

if __name__ == "__main__":
    argparse.ArgumentParser(description="Adoption audit").parse_args()
'''

#: <pkg>/cli*.py: the package's entrypoint, so the package name is the slug.
PKG_CLI = '''\
import argparse

if __name__ == "__main__":
    argparse.ArgumentParser(description="Pkgx tool").parse_args()
'''

#: Outside every candidate pattern (notes/ has no __init__.py). Deliberately
#: unparseable: parsing it would end fixture-a's scan with a SyntaxError and
#: wipe its detected list, so a green scan proves the file was never read.
UNPARSEABLE = "def broken(:\n"

#: Ships an ANSI escape in its docstring, for AC-04's --list escaping.
ANSI_CLI = '''\
"""Red \x1b[31mtool\x1b[0m here."""
import argparse

if __name__ == "__main__":
    argparse.ArgumentParser().parse_args()
'''


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _make_projects(root):
    """fixture-a (the detection cases), fixture-b (a second listed project)."""
    a = os.path.join(root, "fixture-a")
    _write(os.path.join(a, "scripts", "__init__.py"), "")
    _write(os.path.join(a, "scripts", "foo_cli.py"), FOO_CLI)
    _write(os.path.join(a, "scripts", "sub_cli.py"), SUB_CLI)
    _write(os.path.join(a, "scripts", "noparse_cli.py"), NOPARSE_CLI)
    _write(os.path.join(a, "scripts", "grp_cli.py"), GRP_CLI)
    _write(os.path.join(a, "scripts", "arg_cli.py"), ARG_CLI)
    _write(os.path.join(a, "scripts", "nomain_cli.py"), NOMAIN_CLI)
    _write(os.path.join(a, "scripts", "doc_cli.py"), DOC_CLI)
    _write(os.path.join(a, "scripts", "bare_cli.py"), BARE_CLI)
    _write(os.path.join(a, "scripts", "cli_adoption_audit.py"), ADOPTION_CLI)
    _write(os.path.join(a, "pkgx", "__init__.py"), "")
    _write(os.path.join(a, "pkgx", "cli_main.py"), PKG_CLI)
    _write(os.path.join(a, "notes", "ignored_cli.py"), UNPARSEABLE)
    b = os.path.join(root, "fixture-b")
    _write(os.path.join(b, "scripts", "b_cli.py"), PKG_CLI)
    return a, b


#: fixture-unlisted sits on disk beside the others and in NO registry table.
REGISTRY_MD = """\
# Projects

## Active Projects

| Directory | Purpose | Status |
|---|---|---|
| `fixture-a` | detection cases | Active |
| `fixture-b` | a second project | Active |

## Archived

| Directory | Purpose | Status |
|---|---|---|
| `fixture-unlisted` | must not be scanned | Archived |
"""


@pytest.fixture
def fleet(tmp_path):
    """A projects root, a registry listing two of its three projects, a config
    pointing at both, and paths for a throwaway DB and audit log."""
    root = tmp_path / "projects"
    root.mkdir()
    _make_projects(str(root))
    _write(str(root / "fixture-unlisted" / "scripts" / "u_cli.py"), PKG_CLI)

    registry = tmp_path / "PROJECT_REGISTRY.md"
    registry.write_text(REGISTRY_MD, encoding="utf-8")
    config = tmp_path / "config.toml"
    config.write_text(
        "[autodiscover]\n"
        f'project_registry = "{registry}"\n'
        f'projects_root = "{root}"\n',
        encoding="utf-8",
    )

    class Fleet:
        projects_root = str(root)
        project_a = str(root / "fixture-a")
        cfg = str(config)
        db = str(tmp_path / "registry.db")
        log = str(tmp_path / "runs.jsonl")
        tmp = tmp_path

    return Fleet()


def _run(fleet, *extra):
    return main(["autodiscover", "--now", "--config", fleet.cfg,
                 "--db", fleet.db, "--audit-log", fleet.log, *extra])


def _records(fleet):
    with open(fleet.log, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _runs(fleet):
    return [r for r in _records(fleet) if r.get("kind") == "run"]


def _session(fleet):
    return Session(create_engine(f"sqlite:///{fleet.db}"))


def _skip_reason(scan, relpath):
    for entry in scan.skipped:
        if entry["cli_identity_or_project"].endswith(f":{relpath}"):
            return entry["reason"]
    return None


# ==========================================================================
# AC-01 — detect without executing
# ==========================================================================

def test_ac01_proposes_typer_group_without_importing_it(fleet):
    """The headline case: a typer CLI is proposed, no cli row appears, and the
    module-level side effect in its source never ran."""
    assert _run(fleet) == 0

    with _session(fleet) as session:
        proposal = session.get(CliProposal, "fixture-a:scripts/foo_cli.py:app")
        assert proposal is not None
        assert proposal.state == "proposed"
        assert proposal.command_group == "app"
        assert proposal.help_text == "Foo tool"
        assert session.exec(select(Cli)).all() == []

    sentinel = os.path.join(fleet.project_a, "scripts", ".imported-sentinel")
    assert not os.path.exists(sentinel), "a candidate was imported, not parsed"


def test_ac01_detection_spawns_no_subprocess(fleet, monkeypatch):
    """AST only means no subprocess either: `python -c 'import it'` would also
    execute the module, so the spawn ban covers the whole run."""
    def _forbidden(*args, **kwargs):
        raise AssertionError(f"detection spawned a subprocess: {args!r}")

    monkeypatch.setattr(subprocess, "Popen", _forbidden)
    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(subprocess, "check_output", _forbidden)
    assert _run(fleet) == 0
    assert _runs(fleet)[0]["outcome"] == "ok"


def test_ac01_subapp_and_unguarded_modules_are_skipped(fleet):
    """sub_cli is a mounted sub-app, noparse_cli can answer nothing, and
    nomain_cli has no entrypoint. None of the three is a proposal."""
    scan = scan_project("fixture-a", fleet.projects_root)
    assert scan.error is None

    assert classify_standalone(
        os.path.join(fleet.project_a, "scripts", "sub_cli.py")) == "subapp"
    assert _skip_reason(scan, "scripts/sub_cli.py") == "not_standalone:subapp"
    assert _skip_reason(scan, "scripts/noparse_cli.py") == "not_standalone:no_parser"

    assert classify_standalone(
        os.path.join(fleet.project_a, "scripts", "nomain_cli.py")) == "standalone"
    assert _skip_reason(scan, "scripts/nomain_cli.py") == "no_main_guard"

    identities = {d.cli_identity for d in scan.detected}
    for skipped in ("sub_cli", "noparse_cli", "nomain_cli"):
        assert not any(skipped in i for i in identities)


def test_ac01_click_group_identity_is_the_decorated_function(fleet):
    """A click CLI's command group is the function @click.group() decorates."""
    assert _run(fleet) == 0
    with _session(fleet) as session:
        proposal = session.get(CliProposal, "fixture-a:scripts/grp_cli.py:cli")
        assert proposal is not None
        assert proposal.state == "proposed"
        assert proposal.command_group == "cli"
        assert proposal.help_text == "Grp tool."


def test_ac01_main_guarded_argparse_is_proposed_as_main(fleet):
    """No typer and no click: the command group is __main__, help_text comes
    from description= and subcommands from add_parser()."""
    assert _run(fleet) == 0
    with _session(fleet) as session:
        proposal = session.get(CliProposal, "fixture-a:scripts/arg_cli.py:__main__")
        assert proposal is not None
        assert proposal.state == "proposed"
        assert proposal.command_group == "__main__"
        assert proposal.help_text == "Arg tool"
        assert json.loads(proposal.subcommands) == ["one", "two"]


@pytest.mark.parametrize("relpath,expected_help", [
    ("scripts/arg_cli.py", "Arg tool"),            # description= wins
    ("scripts/doc_cli.py", "Doc tool first paragraph."),   # docstring next
    ("scripts/bare_cli.py", ""),                   # neither: empty, not invented
])
def test_ac01_main_help_text_precedence(fleet, relpath, expected_help):
    scan = scan_project("fixture-a", fleet.projects_root)
    found = {d.relpath: d for d in scan.detected}
    assert found[relpath].help_text == expected_help


def test_ac01_subcommands_empty_without_add_parser(fleet):
    scan = scan_project("fixture-a", fleet.projects_root)
    found = {d.relpath: d for d in scan.detected}
    assert found["scripts/doc_cli.py"].subcommands == ()
    assert found["scripts/bare_cli.py"].subcommands == ()


def test_ac01_candidate_patterns_and_slugs(fleet):
    """Candidates are scripts/**/*.py plus <pkg>/cli*.py for a top-level
    directory with __init__.py. Nothing else is parsed, every file is one
    candidate, and a scripts/ file's slug is its stem."""
    found = candidates(fleet.project_a)
    relpaths = [entry["relpath"] for entry in found]

    assert len(relpaths) == len(set(relpaths)), "a file was listed twice"
    assert os.path.join("scripts", "__init__.py") in relpaths
    assert relpaths.count(os.path.join("scripts", "__init__.py")) == 1
    assert os.path.join("pkgx", "cli_main.py") in relpaths
    # notes/ has no __init__.py, so notes/ignored_cli.py is not a candidate.
    assert not any("notes" in r for r in relpaths)
    # pkgx/__init__.py does not start with "cli".
    assert os.path.join("pkgx", "__init__.py") not in relpaths

    scan = scan_project("fixture-a", fleet.projects_root)
    # The unparseable notes/ file would have wiped this list had it been read.
    assert scan.error is None
    slugs = {d.relpath: d.default_slug for d in scan.detected}
    assert slugs["scripts/cli_adoption_audit.py"] == "cli_adoption_audit"
    assert slugs["scripts/arg_cli.py"] == "arg_cli"
    assert slugs["pkgx/cli_main.py"] == "pkgx"


def test_ac01_detected_identities_are_exactly_the_standalone_entrypoints(fleet):
    scan = scan_project("fixture-a", fleet.projects_root)
    assert {d.cli_identity for d in scan.detected} == {
        "fixture-a:scripts/arg_cli.py:__main__",
        "fixture-a:scripts/bare_cli.py:__main__",
        "fixture-a:scripts/cli_adoption_audit.py:__main__",
        "fixture-a:scripts/doc_cli.py:__main__",
        "fixture-a:scripts/foo_cli.py:app",
        "fixture-a:scripts/grp_cli.py:cli",
        "fixture-a:pkgx/cli_main.py:__main__",
    }


# ==========================================================================
# AC-02 — scan scope and path containment
# ==========================================================================

def test_ac02_unlisted_repo_is_not_scanned(fleet):
    """fixture-unlisted is on disk beside the others and under an Archived
    heading in the registry. It is neither scanned nor an error."""
    assert _run(fleet) == 0
    record = _runs(fleet)[0]
    assert record["projects_scanned"] == ["fixture-a", "fixture-b"]
    assert not any("fixture-unlisted" in i for i in record["detected"])
    assert not any("fixture-unlisted" in json.dumps(e) for e in record["errors"])

    with _session(fleet) as session:
        rows = session.exec(select(CliProposal)).all()
        assert not any(p.project == "fixture-unlisted" for p in rows)


def test_ac02_symlinks_out_of_the_project_are_skipped_unread(fleet):
    """A file symlink and a directory symlink that resolve outside the project
    root are skipped as outside_project_root, and their targets are neither
    read nor descended -- proved by making the target unparseable."""
    outside = fleet.tmp / "outside"
    outside.mkdir()
    (outside / "x.py").write_text(UNPARSEABLE, encoding="utf-8")
    scripts = os.path.join(fleet.project_a, "scripts")
    os.symlink(str(outside / "x.py"), os.path.join(scripts, "escape.py"))
    os.symlink(str(outside), os.path.join(scripts, "esc_dir"))

    scan = scan_project("fixture-a", fleet.projects_root)

    # Had either been read, the SyntaxError would be the project's scan error.
    assert scan.error is None
    assert _skip_reason(scan, "scripts/escape.py") == "outside_project_root"
    assert _skip_reason(scan, "scripts/esc_dir") == "outside_project_root"
    assert not any("escape" in d.relpath or "esc_dir" in d.relpath
                   for d in scan.detected)


def test_ac02_symlinked_projects_root_still_contains(fleet):
    """Containment realpaths BOTH sides. The live ~/projects is itself a
    symlink, so comparing a resolved candidate against the configured root
    would call every file an escape."""
    link = fleet.tmp / "projects-link"
    os.symlink(fleet.projects_root, str(link))

    scan = scan_project("fixture-a", str(link))

    assert scan.error is None
    assert len(scan.detected) == 7
    assert not any(e["reason"] == "outside_project_root" for e in scan.skipped)


def test_ac02_scan_scope_covers_only_listed_projects(fleet):
    """--project narrows further; the default run never widens past the table."""
    assert _run(fleet, "--project", "fixture-a") == 0
    assert _runs(fleet)[0]["projects_scanned"] == ["fixture-a"]


# ==========================================================================
# AC-03 — invisible until approved
# ==========================================================================

def _op(canonical_id):
    return next(o for o in OPS if o.canonical_id == canonical_id)


def test_ac03_proposal_is_absent_from_every_agent_surface(fleet, monkeypatch):
    """A proposal is not a cli row, so nothing an agent can reach knows it
    exists: not the three catalog ops, not the two REST routes."""
    assert _run(fleet) == 0
    identity = "fixture-a:scripts/foo_cli.py:app"

    with _session(fleet) as session:
        assert session.get(CliProposal, identity).state == "proposed"

        assert _op("search_cli_catalog").handler(session, "") == []
        assert _op("search_cli_catalog").handler(session, "foo_cli") == []
        assert _op("describe_cli").handler(session, "foo_cli") is None
        chains = _op("plan_cli_chain").handler(session, [], ["text:doc"])
        assert json.dumps(chains).find("foo_cli") == -1

        monkeypatch.setenv("A2A_BEARER_TOKEN", "tok")
        import contextlib
        client = TestClient(create_app(lambda: contextlib.nullcontext(session)))
        headers = {"Authorization": "Bearer tok"}
        listing = client.get("/clis", headers=headers)
        assert listing.status_code == 200 and listing.json() == []
        described = client.get("/clis/foo_cli", headers=headers)
        assert described.json() is None
        assert "foo_cli" not in described.text
        assert identity not in listing.text


def test_ac03_probe_never_spawns_a_proposal(fleet, spawn_spy, clock):
    """probe and probe --smoke iterate cli rows. There are none, so no
    proposal is ever launched -- spawn_spy turns any attempt into a failure."""
    assert _run(fleet) == 0
    with _session(fleet) as session:
        summary = probe_fleet(session, {}, clock)
        smoke = smoke_rows(session, clock)
    assert spawn_spy == []
    assert summary["probed"] == 0
    assert all(summary[k] == 0 for k in
               ("healthy", "unhealthy", "stale", "unknown"))
    assert smoke["pass"] == 0 and smoke["fail"] == 0 and smoke["unknown"] == 0


def test_ac03_the_job_writes_no_cli_row(fleet):
    """Not on the first run, not on a rescan: the only cli write autodiscover
    ever makes is enabled=0 on a row it owns, and that needs an approval
    first."""
    assert _run(fleet) == 0
    assert _run(fleet) == 0

    with sqlite3.connect(fleet.db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cli").fetchone()[0] == 0
        proposals = conn.execute("SELECT COUNT(*) FROM cli_proposal").fetchone()[0]
    assert proposals == 8  # 7 in fixture-a, 1 in fixture-b


def test_ac03_only_approve_creates_the_cli_row(fleet):
    """The counterpart: after `proposals --approve`, the same surfaces return
    it. This is what makes the invisibility above a gate rather than a bug."""
    assert _run(fleet) == 0
    identity = "fixture-a:scripts/arg_cli.py:__main__"
    assert main(["proposals", "--approve", identity, "--db", fleet.db,
                 "--audit-log", fleet.log]) == 0

    with _session(fleet) as session:
        row = session.get(Cli, "arg_cli")
        assert row is not None and row.enabled
        assert row.source_class == "autodiscover"
        assert [c["slug"] for c in queries.search_clis(session, "arg")] == ["arg_cli"]
        assert session.get(CliProposal, identity).state == "active"


def test_ac03_the_jobs_only_cli_write_is_enabled_zero_on_an_owned_row(fleet):
    """AC-03 names one exception to "the job writes no cli row": enabled=0 when
    it retires an entry whose row it owns. Pinned here so the exception stays
    exactly that wide -- no insert, no re-point, no other column.
    """
    assert _run(fleet) == 0
    identity = "fixture-a:scripts/arg_cli.py:__main__"
    assert main(["proposals", "--approve", identity, "--db", fleet.db,
                 "--audit-log", fleet.log]) == 0

    with sqlite3.connect(fleet.db) as conn:
        conn.row_factory = sqlite3.Row
        before = dict(conn.execute(
            "SELECT * FROM cli WHERE slug = 'arg_cli'").fetchone())

    os.remove(os.path.join(fleet.project_a, "scripts", "arg_cli.py"))
    assert _run(fleet) == 0

    with sqlite3.connect(fleet.db) as conn:
        conn.row_factory = sqlite3.Row
        after = dict(conn.execute(
            "SELECT * FROM cli WHERE slug = 'arg_cli'").fetchone())
        assert conn.execute("SELECT COUNT(*) FROM cli").fetchone()[0] == 1

    assert before["enabled"] == 1 and after["enabled"] == 0
    changed = {k for k in before if before[k] != after[k]}
    assert changed == {"enabled"}, f"the job wrote more than enabled: {changed}"

    with _session(fleet) as session:
        assert session.get(CliProposal, identity).state == "retired"


# ==========================================================================
# AC-04 — approval is operator-CLI only
# ==========================================================================

#: The agent-facing surface, pinned as literals. This story adds nothing to
#: any of these lists; a later story that does has to edit this test, which is
#: the point -- approval must never become reachable from MCP, A2A or HTTP.
EXPECTED_OPS = [
    "search_cli_catalog",
    "describe_cli",
    "get_cli_health",
    "get_cli_graph",
    "get_cli_vocabulary",   # US-CLIREG-VOCAB-OP-02: read-only port union
    "plan_cli_chain",
    "list_playbooks",
    "suggest_playbook",
    "resolve_playbook",
]

EXPECTED_A2A_SKILLS = sorted([
    "search-cli-catalog",
    "describe-cli",
    "get-cli-health",
    "get-cli-graph",
    "get-cli-vocabulary",
    "plan-cli-chain",
    "list-playbooks",
    "suggest-playbook",
    "resolve-playbook",
])

EXPECTED_ROUTES = sorted([
    "/.well-known/agent-card.json",
    "/.well-known/ai-catalog.json",
    "/.well-known/mcp-server-card.json",
    "/health",
    "/overview",
    "/clis",
    "/clis/{slug}",
    "/graph",
    "/vocabulary",
    "/playbooks",
    "/playbooks/{slug}",
    "/a2a",
])

_FORBIDDEN = ("proposal", "approve", "reject", "unreject", "revoke", "autodiscover")


def test_ac04_surface_snapshot_is_unchanged(app_session_factory):
    assert [o.canonical_id for o in OPS] == EXPECTED_OPS
    assert mcp_tool_names() == EXPECTED_OPS
    assert sorted(_BY_SKILL) == EXPECTED_A2A_SKILLS
    routes = sorted(r.path for r in create_app(app_session_factory).routes
                    if isinstance(r, APIRoute))
    assert routes == EXPECTED_ROUTES


@pytest.mark.parametrize("word", _FORBIDDEN)
def test_ac04_no_remote_surface_names_a_review_verb(app_session_factory, word):
    """Name-level proof on top of the snapshot: even a renamed op cannot
    smuggle a review verb onto a remote surface."""
    names = ([o.canonical_id for o in OPS] + mcp_tool_names() + list(_BY_SKILL)
             + [r.path for r in create_app(app_session_factory).routes
                if isinstance(r, APIRoute)])
    assert not any(word in name for name in names)


def test_ac04_verbs_are_flat_flags_on_the_console_command():
    """The five verbs live on one console command declared in main.py's
    choices list -- not as subparsers, and not anywhere else."""
    import argparse
    import core.cli.main as cli_main

    source = open(cli_main.__file__, "r", encoding="utf-8").read()
    assert '"autodiscover", "proposals"' in source

    parser = argparse.ArgumentParser(prog="probe-the-parser")
    with pytest.raises(SystemExit):
        # `proposals` is a value of the `command` positional, so an unknown
        # command is refused by the same choices list.
        cli_main.main(["proposalz", "--list"])
    del parser

    flags = {"--list", "--approve", "--reject", "--unreject", "--revoke"}
    for flag in flags:
        assert f'"{flag}"' in source, f"{flag} is not declared on the parser"


def test_ac04_exactly_one_verb_is_required(fleet):
    assert main(["proposals", "--db", fleet.db, "--audit-log", fleet.log]) == 2
    assert main(["proposals", "--list", "--reject", "x", "--db", fleet.db,
                 "--audit-log", fleet.log]) == 2


def test_ac04_list_prints_identity_state_path_sha_and_help(fleet):
    assert _run(fleet) == 0
    with _session(fleet) as session:
        out = ad_proposals.list_proposals(session, fleet.log)
        proposal = session.get(CliProposal, "fixture-a:scripts/arg_cli.py:__main__")

    assert "fixture-a:scripts/arg_cli.py:__main__  [proposed]" in out
    assert os.path.isabs(proposal.path)
    assert proposal.path in out
    assert proposal.content_sha256 in out
    assert len(proposal.content_sha256) == 64
    assert "Arg tool" in out


def test_ac04_list_escapes_control_characters(fleet):
    """help_text is a docstring from a file the registry found on disk. An ANSI
    sequence in it must reach the operator's terminal escaped, never raw."""
    _write(os.path.join(fleet.project_a, "scripts", "ansi_cli.py"), ANSI_CLI)
    assert _run(fleet) == 0

    with _session(fleet) as session:
        stored = session.get(CliProposal,
                             "fixture-a:scripts/ansi_cli.py:__main__")
        assert stored is not None
        out = ad_proposals.list_proposals(session, fleet.log)

    assert "\x1b" not in out, "a raw ANSI escape reached the operator"
    assert "\\x1b[31mtool" in out


def test_ac04_list_is_read_only(fleet):
    """--list must not mutate: an operator reviewing the queue is not acting
    on it."""
    assert _run(fleet) == 0
    with sqlite3.connect(fleet.db) as conn:
        before = conn.execute(
            "SELECT cli_identity, state, updated_at FROM cli_proposal "
            "ORDER BY cli_identity").fetchall()

    assert main(["proposals", "--list", "--db", fleet.db,
                 "--audit-log", fleet.log]) == 0

    with sqlite3.connect(fleet.db) as conn:
        after = conn.execute(
            "SELECT cli_identity, state, updated_at FROM cli_proposal "
            "ORDER BY cli_identity").fetchall()
        assert conn.execute("SELECT COUNT(*) FROM cli").fetchone()[0] == 0
    assert before == after


def test_ac04_review_verbs_reach_no_remote_handler():
    """The ops registry's handlers are catalog and playbook queries only. None
    of them is a proposals function, so no remote caller can reach one even by
    calling an op with crafted arguments."""
    review_funcs = {ad_proposals.approve, ad_proposals.reject,
                    ad_proposals.unreject, ad_proposals.revoke,
                    ad_proposals.list_proposals}
    for op in OPS:
        assert op.handler not in review_funcs
        assert "autodiscover" not in op.handler.__module__


def test_ac04_no_module_outside_the_cli_imports_the_review_verbs():
    """Static proof of the same boundary: only core/cli/main.py imports
    core.autodiscover.proposals. A server, MCP or A2A module that imported it
    would be one refactor away from exposing it."""
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    importers = []
    for dirpath, dirnames, filenames in os.walk(os.path.join(repo, "core")):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for name in filenames:
            if not name.endswith(".py"):
                continue
            path = os.path.join(dirpath, name)
            with open(path, "r", encoding="utf-8") as fh:
                text = fh.read()
            if "autodiscover.proposals" in text or "autodiscover import proposals" in text:
                importers.append(os.path.relpath(path, repo).replace(os.sep, "/"))
    assert sorted(importers) == ["core/cli/main.py"]


def test_ac04_python_version_guard():
    """The fixtures use f-strings and ast features of 3.11+; fail loudly rather
    than mis-detect on an older interpreter."""
    assert sys.version_info >= (3, 11)
