"""Orchestration: scan -> non-blocking lock -> reconcile -> one commit -> audit.

Phase order is the design, not an implementation detail:

1. Config and project-name checks run BEFORE the lock and before the DB opens,
   so a typo costs nothing and leaves no audit record -- a run that never
   started is not a run.
2. The scan reads the filesystem with no lock held. It is the slow phase, and
   holding the registry lock across it would block every other mutating
   command for the duration of a tree walk.
3. Only the write phase takes the lock, non-blocking. Losing it ends the run
   `locked`, exit 0, DB untouched. That tidy exit is exactly why AC-01's
   starvation header exists.
4. Exactly one audit record per run, appended AFTER the commit. The gap
   between commit and append is accepted: a crash there loses the record, not
   the data, and the `unreadable`/`outcome: null` paths make it visible.
"""
import json
import os
import sys
import time
import uuid

from core.autodiscover import audit
from core.autodiscover.config import (
    AutodiscoverConfig, ConfigError, is_valid_project_name, read_project_registry,
)
from core.autodiscover.reconcile import reconcile
from core.autodiscover.scan import scan_project
from core.store.db import get_session, init_db, try_file_lock

#: Seconds between retries when the registry lock is held. Two commits
#: seconds apart are the case this exists for: the later scan finishes while
#: the earlier run still holds the lock.
RETRY_SLEEP_SECONDS = 30


class _RealClock:
    """Same shape as `core.cli.main._RealClock`, plus the sleep the retry loop
    needs. Injected so a test can observe a 30 s wait without taking 30 s."""

    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def _first_line(exc: BaseException) -> str:
    """First line of the exception text, or its class name when it has none.
    `str(exc).splitlines()[0]` raised IndexError on an empty message, so a
    failed run crashed instead of writing its record."""
    lines = str(exc).splitlines()
    return lines[0] if lines else type(exc).__name__


def _db_lock_path(db_path: str) -> str:
    """The lock every mutating registry command already uses. Shared on
    purpose: a scan must contend with populate and probe, not sidestep them."""
    return db_path + ".lock"


def run_autodiscover(*, db: str, config: AutodiscoverConfig, audit_log: str,
                     trigger: str, only_project: str | None = None,
                     retry_locked: int = 0, allow_mass_retire: bool = False,
                     clock=None, stdout=None) -> int:
    """Run one scan. Returns the process exit code and appends exactly one
    run record -- except on an input refusal, which appends none."""
    clock = clock or _RealClock()
    stdout = stdout or sys.stdout

    try:
        valid, invalid = read_project_registry(config.project_registry)
        registry_error = None
    except OSError as exc:
        # The keys were there, so the run started: it ends `failed` with a
        # record below, like an empty registry, instead of exit 2 without one.
        valid, invalid, registry_error = [], [], exc
    if only_project is not None:
        # Checked here, before the lock and before init_db: an unknown project
        # must not create a DB file or leave an audit record.
        if not is_valid_project_name(only_project):
            print(f"autodiscover: invalid project name: {only_project}",
                  file=sys.stderr)
            return 2
        if valid and only_project not in valid:
            print(f"autodiscover: project not in registry: {only_project}",
                  file=sys.stderr)
            return 2

    started_at = clock.now()
    run_id = str(uuid.uuid4())
    selected = [only_project] if only_project is not None else list(valid)
    record = audit.new_run_record(run_id, started_at, trigger, selected)
    record["skipped"] = [{"cli_identity_or_project": name,
                          "reason": "invalid_project_name"} for name in invalid]

    if not valid:
        # Zero valid projects is a broken input, not an empty fleet: retiring
        # everything would be the alternative reading.
        record["outcome"] = "failed"
        record["finished_at"] = clock.now()
        if registry_error is not None:
            record["errors"] = [{
                "project": "", "error_class": type(registry_error).__name__,
                "message": _first_line(registry_error)}]
        else:
            record["errors"] = [{
                "project": "", "error_class": "EmptyProjectRegistry",
                "message": f"no valid projects in {config.project_registry}"}]
        audit.append_record(audit_log, record)
        print("autodiscover: project registry yielded no valid projects",
              file=sys.stderr)
        return 1

    attempts = 1
    while True:
        scans = [scan_project(name, config.projects_root) for name in selected]
        # The design note's schema: one object per detection, not a bare id.
        record["detected"] = sorted(
            ({"cli_identity": d.cli_identity, "project": d.project,
              "path": d.path, "command_group": d.command_group}
             for s in scans for d in s.detected),
            key=lambda item: item["cli_identity"])
        with try_file_lock(_db_lock_path(db)) as acquired:
            if acquired:
                try:
                    engine = init_db(db)
                    with get_session(engine) as session:
                        result = reconcile(
                            session, scans, registry_projects=set(valid),
                            only_project=only_project,
                            allow_mass_retire=allow_mass_retire, now=clock.now())
                        session.commit()
                except Exception as exc:          # noqa: BLE001 - recorded, not swallowed
                    record["outcome"] = "failed"
                    record["attempts"] = attempts
                    record["finished_at"] = clock.now()
                    record["errors"].append({"project": "",
                                             "error_class": type(exc).__name__,
                                             "message": _first_line(exc)})
                    audit.append_record(audit_log, record)
                    print(f"autodiscover: {type(exc).__name__}: {exc}",
                          file=sys.stderr)
                    return 1
                break
        # Lock held elsewhere.
        if attempts <= retry_locked:
            clock.sleep(RETRY_SLEEP_SECONDS)
            attempts += 1
            continue
        record["outcome"] = "locked"
        record["attempts"] = attempts
        record["finished_at"] = clock.now()
        audit.append_record(audit_log, record)
        print(json.dumps({"outcome": "locked", "attempts": attempts}), file=stdout)
        return 0

    record["proposed_new"] = result.proposed_new
    record["updated"] = result.updated
    record["retired"] = result.retired
    record["skipped"].extend(result.skipped)
    record["errors"].extend(result.errors)
    record["attempts"] = attempts
    record["outcome"] = "partial" if record["errors"] else "ok"
    record["finished_at"] = clock.now()
    audit.append_record(audit_log, record)

    # AC-03's value check reads these two labelled lines. They are the whole
    # premise of the schedule: `proposed_new` is how many CLIs no existing
    # path registered, `already_registered` how many a hand run already had.
    # If the first is 0, the premise is falsified and no schedule is created.
    print(f"proposed_new: {len(result.proposed_new)}", file=stdout)
    print(f"already_registered: {len(result.already_registered)}", file=stdout)
    print(json.dumps({"outcome": record["outcome"], "attempts": attempts,
                      "run_id": run_id,
                      "projects_scanned": record["projects_scanned"]}),
          file=stdout)
    return 0


def run_from_args(args, *, clock=None, stdout=None) -> int:
    """Translate parsed argv into a run. Raises ConfigError for a bad config,
    which the caller turns into exit 2 with no audit record."""
    from core.cli.main import load_config
    from core.autodiscover.config import load_autodiscover_config

    cfg = load_autodiscover_config(load_config(args.config))
    return run_autodiscover(
        db=args.db, config=cfg,
        audit_log=os.path.expanduser(args.audit_log),
        trigger=args.trigger, only_project=args.project,
        retry_locked=args.retry_locked,
        allow_mass_retire=args.allow_mass_retire,
        clock=clock, stdout=stdout)


__all__ = ["run_autodiscover", "run_from_args", "ConfigError",
           "RETRY_SLEEP_SECONDS"]
