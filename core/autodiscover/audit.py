"""discovery-runs.jsonl: what every run and every review did.

Self-written JSONL under its own lock. Two record kinds share the file:
`run` (one per `autodiscover` invocation) and `review` (one per
`proposals` verb). Readers MUST filter on `kind` -- a reader that counts
every line conflates an operator rejecting a proposal with a scan that could
not take the lock.

Nothing here imports 00_Governance's `scripts/lib`: the atomic-rewrite
pattern is cloned from `core/remediation/run.py::write_proposals` instead, so
the registry stays installable without the governance checkout.
"""
import getpass
import json
import os
import sys
import tempfile
import time

from core.store.db import with_file_lock

DEFAULT_AUDIT_LOG = os.path.join(
    "~", ".local", "state", "a2a-cli-registry", "discovery-runs.jsonl")

#: Retention: a record survives while it is among the newest KEEP_NEWEST OR
#: younger than KEEP_DAYS. Either condition alone keeps it, so a quiet month
#: does not erase the history and a busy week does not keep 10 000 lines.
KEEP_NEWEST = 200
KEEP_DAYS = 90

#: Outcomes that mean the scan reached the DB and wrote what it found.
PRODUCTIVE_OUTCOMES = ("ok", "partial")
#: Outcomes that mean it did not.
STARVED_OUTCOMES = ("locked", "failed")


def _escape_control(text: str) -> str:
    r"""Map every C0 control character and DEL to a literal `\xNN`.

    Audit fields are printed to a terminal. `started_at` is CLI-sourced (it
    comes back from a file an operator can edit, and `--audit-log` names that
    file), so an `\x1b[` sequence in it would otherwise repaint the operator's
    screen while they read a security-relevant header.
    """
    out = []
    for ch in text:
        if ord(ch) < 32 or ch == "\x7f":
            out.append("\\x%02x" % ord(ch))
        else:
            out.append(ch)
    return "".join(out)


def _record_time(record: dict) -> float:
    """The timestamp a record is aged by: runs carry `started_at`, reviews `at`."""
    for key in ("started_at", "at"):
        value = record.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return 0.0


def new_run_record(run_id: str, started_at: float, trigger: str,
                   projects_scanned: list[str]) -> dict:
    """A run record with every list field present and `outcome` still unset.

    All keys exist from the start so a reader never has to distinguish
    "absent" from "empty" -- except `outcome`, whose None is meaningful: a
    record with `outcome: null` is a run that died between the scan and the
    append.
    """
    return {
        "kind": "run",
        "run_id": run_id,
        "started_at": started_at,
        "finished_at": None,
        "trigger": trigger,
        "projects_scanned": list(projects_scanned),
        "outcome": None,
        "attempts": 1,
        "detected": [],
        "proposed_new": [],
        "updated": [],
        "retired": [],
        "skipped": [],
        "errors": [],
    }


def review_record(action: str, cli_identity: str, slug: str | None,
                  from_state: str, to_state: str, **extra) -> dict:
    """One operator review verb. `user` and `stdin_isatty` are the evidence
    that a human, not a job, performed it."""
    record = {
        "kind": "review",
        "action": action,
        "cli_identity": cli_identity,
        "slug": slug,
        "from_state": from_state,
        "to_state": to_state,
        "at": time.time(),
        "user": getpass.getuser(),
        "stdin_isatty": sys.stdin.isatty(),
    }
    record.update(extra)
    return record


def _prune(lines: list[str], now: float) -> list[str]:
    """Drop records that are neither among the newest KEEP_NEWEST nor younger
    than KEEP_DAYS. A line that will not parse is kept: pruning is not the
    place to decide a damaged line is worthless, and dropping it would hide
    the damage from the `unreadable` count the header reports."""
    cutoff = now - KEEP_DAYS * 86400
    keep: list[str] = []
    for index, line in enumerate(reversed(lines)):
        if index < KEEP_NEWEST:
            keep.append(line)
            continue
        try:
            record = json.loads(line)
        except (ValueError, TypeError):
            keep.append(line)
            continue
        if _record_time(record) >= cutoff:
            keep.append(line)
    keep.reverse()
    return keep


def append_record(audit_log: str, record: dict) -> None:
    """Append one JSON line under `<audit_log>.lock`, then prune.

    The rewrite is tempfile + os.replace so a crash mid-prune leaves the old
    complete file, not a truncated one. It happens only when pruning actually
    removed a line: the common append touches nothing else.
    """
    path = os.path.expanduser(audit_log)
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    with with_file_lock(path + ".lock"):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        kept = _prune(lines, time.time())
        if len(kept) != len(lines):
            fd, tmp = tempfile.mkstemp(dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    for line in kept:
                        out.write(line + "\n")
                os.replace(tmp, path)
            except OSError:
                os.unlink(tmp)
                raise


def read_run_records(audit_log: str) -> tuple[list[dict], int]:
    """Return (run records in file order, count of unreadable lines).

    "Unreadable" is a line that is not valid JSON, or that lacks `kind`,
    `outcome` or `started_at` -- the three fields the header is computed
    from. This file is self-written and `append_record` can lose or truncate
    its last line on a crash, so a damaged line is expected, not exceptional:
    it is counted, never raised.

    `review` records are excluded here, not filtered by the caller: they
    share the file and would otherwise be counted as starved runs.
    """
    path = os.path.expanduser(audit_log)
    runs: list[dict] = []
    unreadable = 0
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return [], 0
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, TypeError):
            unreadable += 1
            continue
        if not isinstance(record, dict):
            unreadable += 1
            continue
        # `kind` is resolved FIRST. A review record legitimately carries no
        # `outcome` or `started_at`, so checking those keys before the kind
        # filter would count every operator review as log corruption -- the
        # `unreadable` count would climb with each approval.
        if "kind" not in record:
            unreadable += 1
            continue
        if record["kind"] != "run":
            continue
        if "outcome" not in record or "started_at" not in record:
            unreadable += 1
            continue
        runs.append(record)
    return runs, unreadable


def starvation_header(audit_log: str) -> str:
    """One line naming the last run that actually wrote, and how many runs
    since then did not.

    This is the whole point of the header: a scan that loses the DB lock
    exits 0 and prints a tidy summary, so a schedule can starve for weeks
    while every exit code says success. The count after the last productive
    run is the only place that shows up.
    """
    runs, unreadable = read_run_records(audit_log)
    last_index = None
    for index, record in enumerate(runs):
        if record.get("outcome") in PRODUCTIVE_OUTCOMES:
            last_index = index
    if last_index is None:
        started = "never"
        outcome_text = ""
        starved = sum(1 for r in runs if r.get("outcome") in STARVED_OUTCOMES)
    else:
        last = runs[last_index]
        started = _escape_control(str(last.get("started_at")))
        outcome_text = f" ({last.get('outcome')})"
        starved = sum(1 for r in runs[last_index + 1:]
                      if r.get("outcome") in STARVED_OUTCOMES)
    header = (f"last successful run: {started}{outcome_text}; "
              f"locked/failed since: {starved}")
    if unreadable:
        header += f"; unreadable: {unreadable}"
    return header
