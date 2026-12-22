"""State transitions, computed from ONE read taken under the lock.

`cli_proposal.state` is the only lifecycle authority, and it joins `cli` by
`cli_proposal.slug = cli.slug` -- the `cli` primary key, set once on approval
and never by path. This REPLACES the design note's Entry-state line ("active
means ... AND a cli row with that path"): a path is a mutable column any
writer may overwrite, so a definition that reads it cannot tell a row that
drifted from a row that is gone.

`cli.enabled` is a projection of the state, written at exactly two moments --
1 on approve, 0 on retire -- and only while the registry owns the row.
Ownership is `source_class == "autodiscover"` AND the row's path resolving to
the proposal's path. A row a human registered by hand, one another feed owns,
and one another writer re-pointed are each reported and left byte-identical,
including on the run that retires the entry behind them.

This module mutates session objects and does NOT commit: the caller commits
once, so a crash mid-reconcile leaves no half-applied transition set.
"""
import json
import os
from dataclasses import dataclass, field

from sqlmodel import select

from core.models import Cli, CliProposal
from core.autodiscover.scan import Detected, ProjectScan

#: Written to `cli.source_class` by approve; read here as the ownership test.
AUTODISCOVER_SOURCE_CLASS = "autodiscover"

#: Retire breaker: refuse a mass retire when BOTH hold. The floor stops the
#: fraction from firing on a project with one or two entries, where a single
#: legitimate deletion is 100%.
BREAKER_FLOOR = 3
BREAKER_FRACTION = 0.30

_LIVE_STATES = ("proposed", "active", "rejected")


@dataclass
class ReconcileResult:
    proposed_new: list[str] = field(default_factory=list)
    updated: list[dict] = field(default_factory=list)
    retired: list[str] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    #: Detected identities that an existing `cli` row already covers. Counted
    #: separately from `skipped` because the AC-03 value check needs it as a
    #: number, and "already registered" is the one skip reason that is good
    #: news rather than a problem.
    already_registered: list[str] = field(default_factory=list)


def owns_row(row: Cli, proposal: CliProposal) -> bool:
    """True when the registry may write this row's `enabled` flag."""
    if row.source_class != AUTODISCOVER_SOURCE_CLASS:
        return False
    if not row.path or not proposal.path:
        return False
    return os.path.realpath(row.path) == os.path.realpath(proposal.path)


def _rows_by_realpath(session) -> dict[str, list[Cli]]:
    out: dict[str, list[Cli]] = {}
    for row in session.exec(select(Cli)).all():
        if not row.path:
            continue
        out.setdefault(os.path.realpath(row.path), []).append(row)
    return out


def _refresh(proposal: CliProposal, d: Detected, now: float,
             result: ReconcileResult) -> None:
    """Record every metadata field that changed, then write all of them."""
    incoming = {
        "help_text": d.help_text,
        "subcommands": json.dumps(list(d.subcommands)),
        "content_sha256": d.content_sha256,
    }
    for fieldname, new in incoming.items():
        old = getattr(proposal, fieldname)
        if old != new:
            result.updated.append({"cli_identity": proposal.cli_identity,
                                   "field": fieldname, "old": old, "new": new})
            setattr(proposal, fieldname, new)
            proposal.updated_at = now


def reconcile(session, scans: list[ProjectScan], *, registry_projects: set[str],
              only_project: str | None, allow_mass_retire: bool,
              now: float) -> ReconcileResult:
    """Compute and apply every transition. Does not commit."""
    result = ReconcileResult()
    rows_by_path = _rows_by_realpath(session)
    proposals = {p.cli_identity: p
                 for p in session.exec(select(CliProposal)).all()}

    for scan in scans:
        if scan.error is not None:
            # A project whose scan failed contributes nothing and retires
            # nothing. Its error is already on the run record.
            result.errors.append(scan.error)
            continue
        result.skipped.extend(scan.skipped)
        detected_identities = {d.cli_identity for d in scan.detected}

        for d in scan.detected:
            proposal = proposals.get(d.cli_identity)
            target = os.path.realpath(d.path)
            own_slug = proposal.slug if proposal else None
            # Membership is by slug alone. A row that IS this entry's row but
            # whose `source_class` another writer overwrote is drift, reported
            # by `_check_active_row` -- counting it as a foreign registration
            # would report the entry's own slug as the one that beat it to the
            # path.
            foreign = [r for r in rows_by_path.get(target, [])
                       if r.slug != own_slug]
            if foreign and proposal is not None and proposal.state == "active":
                # A SECOND registration of a path this entry is already active
                # on: `populate` or `register_cli.py` registered the same
                # script under another slug. Two rows now claim one file and
                # neither is wrong on its own, so the job reports the standoff
                # with both slugs and changes nothing. The operator breaks it
                # with `proposals --revoke` here, or by retiring the other row
                # through whatever path owns it.
                result.skipped.append({
                    "cli_identity_or_project": d.cli_identity,
                    "reason": "duplicate_registration",
                    "slug": own_slug,
                    "other_slug": foreign[0].slug,
                })
                continue
            if foreign:
                # A `cli` row already covers this file. Never propose a
                # second path to the same tool, and never touch the row.
                result.skipped.append({
                    "cli_identity_or_project": d.cli_identity,
                    "reason": "already_registered",
                    "slug": foreign[0].slug,
                })
                result.already_registered.append(d.cli_identity)
                if proposal is not None and proposal.state == "proposed":
                    proposal.state = "retired"
                    proposal.updated_at = now
                    result.retired.append(d.cli_identity)
                continue

            if proposal is None:
                session.add(CliProposal(
                    cli_identity=d.cli_identity, project=d.project, path=d.path,
                    command_group=d.command_group, state="proposed",
                    help_text=d.help_text,
                    subcommands=json.dumps(list(d.subcommands)),
                    content_sha256=d.content_sha256,
                    first_seen_at=now, last_seen_at=now, updated_at=now))
                result.proposed_new.append(d.cli_identity)
                continue

            proposal.last_seen_at = now
            if proposal.state == "proposed":
                _refresh(proposal, d, now, result)
            elif proposal.state == "active":
                _check_active_row(session, proposal, target, result)
                _refresh(proposal, d, now, result)
            elif proposal.state == "rejected":
                result.skipped.append({"cli_identity_or_project": d.cli_identity,
                                       "reason": "previously_rejected"})
            elif proposal.state == "retired":
                proposal.state = "proposed"
                _refresh(proposal, d, now, result)
                proposal.updated_at = now
                result.proposed_new.append(d.cli_identity)

        _retire_absent(session, scan.project, detected_identities, proposals,
                       allow_mass_retire=allow_mass_retire, now=now,
                       result=result)

    if only_project is None:
        # Only a full run may judge a project absent from the registry: a
        # single-project run has no opinion about the projects it never read.
        known = {p.project for p in proposals.values()}
        for project in sorted(known - registry_projects):
            result.skipped.append({"cli_identity_or_project": project,
                                   "reason": "project_not_in_registry"})
    return result


def _check_active_row(session, proposal: CliProposal, target: str,
                      result: ReconcileResult) -> None:
    """Report, never repair, the `cli` row behind an active proposal.

    The join is `cli_proposal.slug = cli.slug`, the `cli` primary key, never
    path. A row whose `path` another writer overwrote is still THIS entry's
    row and must read as drift; a path lookup would not find it and would
    report `cli_row_missing` -- the one reason that says the operator may
    re-approve, which here would insert a second row for one file.

    `source_class` drift is reported ahead of a cleared `enabled` flag: once
    the row belongs to another feed its flag is not the registry's to read,
    so "it drifted" is the fact the operator acts on, not "it is disabled".
    """
    row = session.get(Cli, proposal.slug) if proposal.slug else None
    if row is None:
        result.skipped.append({"cli_identity_or_project": proposal.cli_identity,
                               "reason": "cli_row_missing"})
        return
    if row.source_class != AUTODISCOVER_SOURCE_CLASS:
        result.skipped.append({"cli_identity_or_project": proposal.cli_identity,
                               "reason": "cli_row_drifted:source_class"})
        return
    if not row.path or os.path.realpath(row.path) != target:
        result.skipped.append({"cli_identity_or_project": proposal.cli_identity,
                               "reason": "cli_row_drifted:path"})
        return
    if not row.enabled:
        result.skipped.append({"cli_identity_or_project": proposal.cli_identity,
                               "reason": "cli_row_disabled_externally"})


def _retire_absent(session, project: str, detected: set[str],
                   proposals: dict[str, CliProposal], *, allow_mass_retire: bool,
                   now: float, result: ReconcileResult) -> None:
    """Retire this project's entries whose source the scan did not find.

    "Not detected" covers delete, rename, and a file reclassified to
    `subapp`/`no_parser` -- all of them mean the identity no longer names a
    standalone CLI at that path.
    """
    entries = [p for p in proposals.values() if p.project == project]
    live = [p for p in entries if p.state != "retired"]
    candidates = [p for p in live if p.cli_identity not in detected
                  and p.state in _LIVE_STATES]
    if not candidates:
        return
    n, m = len(candidates), len(live)
    if not allow_mass_retire and n >= BREAKER_FLOOR and (n / m) >= BREAKER_FRACTION:
        # A projects_root pointed at the wrong tree detects nothing and would
        # retire a whole project in one run. Refuse and report instead.
        result.errors.append({
            "project": project, "error_class": "MassRetireBreaker",
            "message": f"{n}/{m} entries would retire",
        })
        return
    for proposal in candidates:
        was_active = proposal.state == "active"
        proposal.state = "retired"
        proposal.updated_at = now
        result.retired.append(proposal.cli_identity)
        if was_active and proposal.slug:
            row = session.get(Cli, proposal.slug)
            if row is not None and owns_row(row, proposal):
                row.enabled = False
            elif row is not None:
                result.skipped.append({
                    "cli_identity_or_project": proposal.cli_identity,
                    "reason": "cli_row_drifted:source_class"
                    if row.source_class != AUTODISCOVER_SOURCE_CLASS
                    else "cli_row_drifted:path",
                })
            else:
                result.skipped.append({
                    "cli_identity_or_project": proposal.cli_identity,
                    "reason": "cli_row_missing"})
