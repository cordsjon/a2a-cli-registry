"""The review verbs: the ONLY path that writes a `cli` row from a proposal.

Deliberately CLI-only. No op, MCP tool, A2A skill or HTTP route reaches any
of this: an agent that could approve its own discovery would close the loop
the proposal queue exists to keep open.

Each verb is one transaction and one state transition:

    proposed -> active      approve    (inserts or re-points the `cli` row)
    proposed -> rejected    reject
    rejected -> proposed    unreject
    active   -> rejected    revoke     (the response to a bad approval)
    retired  -> proposed    (reconcile only, on reappearance)

`revoke` is what makes an approval reversible. Without it the threat model's
"undo a bad approval" named no reachable command: `--reject` acts only on
`proposed`, and `lifecycle` is unimplemented (`core/cli/main.py:228-233`).
"""
import json
import os

from sqlmodel import select

from core.models import Cli, CliProposal
from core.autodiscover.audit import _escape_control, starvation_header
from core.autodiscover.reconcile import AUTODISCOVER_SOURCE_CLASS, owns_row
from core.autodiscover.scan import _default_slug


class ReviewRefused(Exception):
    """The verb does not apply. One stderr line, exit 1, nothing written and
    no audit record: a refused review did not happen."""


def launch_spec_for(slug: str, path: str) -> str:
    """The launch_spec shape `register_cli.py` writes, re-implemented here so
    an approved row is indistinguishable from a hand-registered one."""
    return json.dumps({"kind": "python_module", "entrypoint": slug,
                       "args_schema": {}, "script_path": path})


def _require(session, cli_identity: str, expected: str) -> CliProposal:
    proposal = session.get(CliProposal, cli_identity)
    if proposal is None:
        raise ReviewRefused(f"no such proposal: {cli_identity}")
    if proposal.state != expected:
        raise ReviewRefused(
            f"{cli_identity} is {proposal.state}, not {expected}")
    return proposal


def _mark_active(proposal: CliProposal, slug: str, now: float) -> None:
    proposal.state = "active"
    proposal.slug = slug
    proposal.updated_at = now


def approve(session, cli_identity: str, slug: str | None, now: float) -> dict:
    """proposed -> active, inserting or re-pointing exactly one `cli` row."""
    proposal = _require(session, cli_identity, "proposed")
    chosen = slug or _default_slug(_relpath_of(proposal))
    extra: dict = {}
    row = session.get(Cli, chosen)
    spec = launch_spec_for(chosen, proposal.path)
    if row is None:
        session.add(Cli(
            slug=chosen, lang="python", project=proposal.project,
            path=proposal.path, launch_spec=spec,
            description=proposal.help_text, description_provenance=None,
            source_class=AUTODISCOVER_SOURCE_CLASS, enabled=True,
            last_seen_at=now, updated_at=now))
    elif row.path and os.path.realpath(row.path) == os.path.realpath(proposal.path):
        # The reappearance case: the same file came back after a retire.
        row.enabled = True
        row.description = proposal.help_text
        row.launch_spec = spec
        row.updated_at = now
    elif (row.source_class == AUTODISCOVER_SOURCE_CLASS and not row.enabled
            and _retired_holder(session, chosen) is not None):
        # The rename case: the row's old identity retired, this one replaces
        # it. Re-point rather than insert a second row for one tool.
        previous = _retired_holder(session, chosen)
        previous.slug = None
        extra["previous_identity"] = previous.cli_identity
        row.path = proposal.path
        row.project = proposal.project
        row.launch_spec = spec
        row.description = proposal.help_text
        row.enabled = True
        row.updated_at = now
    else:
        raise ReviewRefused(
            f"slug {chosen} already belongs to {row.slug} at {row.path}")
    _mark_active(proposal, chosen, now)
    session.commit()
    return {"action": "approve", "cli_identity": cli_identity, "slug": chosen,
            "from_state": "proposed", "to_state": "active", **extra}


def _relpath_of(proposal: CliProposal) -> str:
    """The proposal's relpath, recovered from its identity rather than its
    path: the identity is `<project>:<relpath>:<group>`, so it survives a
    projects_root that was configured differently from the one in the path."""
    parts = proposal.cli_identity.split(":")
    return parts[1] if len(parts) >= 3 else os.path.basename(proposal.path)


def _retired_holder(session, slug: str) -> CliProposal | None:
    for candidate in session.exec(
            select(CliProposal).where(CliProposal.slug == slug)).all():
        if candidate.state == "retired":
            return candidate
    return None


def reject(session, cli_identity: str, now: float) -> dict:
    proposal = _require(session, cli_identity, "proposed")
    proposal.state = "rejected"
    proposal.updated_at = now
    session.commit()
    return {"action": "reject", "cli_identity": cli_identity,
            "slug": proposal.slug, "from_state": "proposed",
            "to_state": "rejected"}


def unreject(session, cli_identity: str, now: float) -> dict:
    proposal = _require(session, cli_identity, "rejected")
    proposal.state = "proposed"
    proposal.updated_at = now
    session.commit()
    return {"action": "unreject", "cli_identity": cli_identity,
            "slug": proposal.slug, "from_state": "rejected",
            "to_state": "proposed"}


def revoke(session, cli_identity: str, now: float) -> tuple[dict, str | None]:
    """active -> rejected: undo an approval that should not have happened.

    Disables the `cli` row only when the registry owns it. A row that drifted
    to another feed, or that a human re-pointed, keeps its state and the
    caller is told so -- the proposal is still revoked, because
    `cli_proposal.state` is the authority and the row is a projection the
    registry has lost the right to write.

    Sticky like any rejection: a later scan that still sees the source leaves
    it `rejected`. It comes back only through `--unreject` and a fresh
    `--approve`.

    Returns (review record fields, a note for the operator or None).
    """
    proposal = _require(session, cli_identity, "active")
    note = None
    slug = proposal.slug
    if slug:
        row = session.get(Cli, slug)
        if row is None:
            note = f"cli row {slug} is already gone; left as it is"
        elif owns_row(row, proposal):
            row.enabled = False
        else:
            note = (f"cli row {slug} is not owned by autodiscover "
                    f"(source_class={row.source_class}); left as it is")
    proposal.state = "rejected"
    proposal.updated_at = now
    session.commit()
    return ({"action": "revoke", "cli_identity": cli_identity, "slug": slug,
             "from_state": "active", "to_state": "rejected"}, note)


def list_proposals(session, audit_log: str) -> str:
    """The starvation header, then one block per proposal.

    Every CLI-sourced string goes through `_escape_control` before it reaches
    the terminal: `help_text` is a docstring from a file the registry found on
    disk, and an ANSI sequence in it would repaint the screen of the operator
    deciding whether to trust that file.
    """
    out = [starvation_header(audit_log)]
    rows = session.exec(select(CliProposal).order_by(CliProposal.cli_identity)).all()
    if not rows:
        out.append("no proposals")
        return "\n".join(out)
    for proposal in rows:
        out.append("")
        out.append(f"{_escape_control(proposal.cli_identity)}  [{proposal.state}]")
        out.append(f"  path:    {_escape_control(proposal.path)}")
        out.append(f"  group:   {_escape_control(proposal.command_group)}")
        out.append(f"  sha256:  {_escape_control(proposal.content_sha256)}")
        out.append(f"  help:    {_escape_control(proposal.help_text)}")
        if proposal.slug:
            out.append(f"  slug:    {_escape_control(proposal.slug)}")
    return "\n".join(out)
