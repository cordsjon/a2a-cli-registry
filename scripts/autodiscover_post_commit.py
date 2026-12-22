#!/usr/bin/env python3
"""Post-commit hook step: route new/removed ``scripts/*.py`` through autodiscover.

This is section 2 of ``00_Governance/githooks/post-commit`` after US-CLIREG-
AUTODISCOVER-10 (Q834). The old section 2 called
``00_Governance/scripts/register_cli.py`` directly, so a commit wrote a live
``cli`` row with no review: a new CLI was agent-callable the moment it existed.
This step writes NOTHING. It starts::

    <bin> autodiscover --now --project 00_Governance --trigger post-commit \\
          --retry-locked 3 --config <cfg> --db <db>

and returns, so detection, dedup and the lock are the job's -- one heuristic
shared with the schedule, and a new CLI waits for
``a2a-cli-registry proposals --approve``.

Why Python and not bash
-----------------------
The scan must outlive the commit. ``nohup`` plus ``disown`` does not detach on
macOS (see ``00_Governance/scripts/spec_review_spawn.py``), and macOS ships no
``setsid``, so there is no shell idiom for it here. This mirrors
``spec_review_spawn.py:47-58`` instead: ``Popen(start_new_session=True)`` with
stdin on ``DEVNULL`` and output appended to a log file, away from the inherited
descriptors -- an argument error or crash of the detached run leaves a trace
rather than vanishing or writing into the committer's terminal.

Why the paths come from the committing checkout
-----------------------------------------------
``git diff-tree`` runs in the hook's working directory, NOT under a fixed root.
``core.hooksPath`` is shared by every worktree, and git starts a hook at the top
level of the checkout that committed, so the working directory is the one
checkout whose HEAD is the commit that just happened. ``--diff-filter=AD`` without ``-M`` makes ``diff-tree`` report a
rename as one D plus one A, so both sides of a rename fire.

Nothing from the commit is passed as an argument: the argv below is fixed, and
the three overridable values come from the committing user's own environment,
which can already run code as that user.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

#: The project scanned by this hook. 00_Governance is the only repo whose
#: post-commit wires this step today; `autodiscover --project` takes the name as
#: it appears in PROJECT_REGISTRY.md.
PROJECT = "00_Governance"

#: Recorded on the audit record of the run so a proposal can be traced back to
#: the commit path rather than the schedule.
TRIGGER = "post-commit"

#: A lock held by another writer is retried this many times (30 s apart,
#: AC-32). A run that still cannot take it records `outcome: "locked"`; because
#: a scan reads the whole source tree, the next run proposes what was missed.
RETRY_LOCKED = "3"

#: Appended to by every detached run. Grows by what each run prints and is NOT
#: rotated by this story -- a named gap.
LOG_PATH = Path("~/.local/state/a2a-cli-registry/post-commit.log")

#: `$REGISTRY_DB` is `core/cli/main.py`'s DB_ENV_VAR, so one override moves the
#: hook and the serve script together.
DB_ENV_VAR = "REGISTRY_DB"
DEFAULT_DB = "~/.hermes/cli-registry.db"

#: The operator config of AC-31. The hook never creates it: its absence is the
#: rollout gate, not an error to paper over.
CONFIG_ENV_VAR = "A2A_AUTODISCOVER_CONFIG"
DEFAULT_CONFIG = "~/.config/a2a-cli-registry/autodiscover.toml"

BIN_ENV_VAR = "A2A_CLI_REGISTRY_BIN"
BIN_NAME = "a2a-cli-registry"

STARTED_LINE = (
    f"post-commit: cli autodiscover started for {PROJECT}; "
    f"new CLIs need {BIN_NAME} proposals --approve"
)

#: Only a Python file directly under scripts/ counts. Mirrors the old section
#: 2's `^scripts/.*\.py$`; the CLI-marker heuristic itself now lives in
#: autodiscover (AC-01 of US-CLIREG-AUTODISCOVER-02), not here, so the hook and
#: the schedule cannot disagree about what a CLI is.
def _is_candidate(rel_path: str) -> bool:
    return rel_path.startswith("scripts/") and rel_path.endswith(".py")


def _changed_paths(repo: Path) -> list[str]:
    """Paths added or deleted by HEAD, read in the committing checkout.

    A root commit has no parent, so `diff-tree HEAD` prints nothing and the hook
    stays quiet -- a fresh repo's first commit proposes nothing.
    """
    out = subprocess.run(
        ["git", "diff-tree", "--no-commit-id", "--name-only", "-r",
         "--diff-filter=AD", "HEAD"],
        cwd=str(repo), check=True, capture_output=True, text=True,
    ).stdout
    return [line for line in out.splitlines() if line]


def _skip(reason: str) -> int:
    print(f"post-commit: cli autodiscover skipped: {reason}", file=sys.stderr)
    return 0


def _resolve_bin() -> str | None:
    override = os.environ.get(BIN_ENV_VAR)
    if override:
        return override
    return shutil.which(BIN_NAME)


def main(argv: list[str] | None = None) -> int:
    """Always returns 0. A post-commit hook must never fail the commit, and a
    registry that cannot be reached is not a reason to lose a commit."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default=".",
                    help="the committing checkout (default: cwd, as the hook runs)")
    args = ap.parse_args(argv)

    repo = Path(args.repo)
    try:
        changed = _changed_paths(repo)
    except (OSError, subprocess.SubprocessError) as exc:
        return _skip(f"cannot read the commit's paths: {exc}")
    if not any(_is_candidate(p) for p in changed):
        return 0

    binary = _resolve_bin()
    if not binary:
        return _skip(f"no {BIN_NAME} on PATH (set ${BIN_ENV_VAR})")
    if not os.path.isfile(binary) or not os.access(binary, os.X_OK):
        return _skip(f"not an executable file: {binary}")

    config = Path(os.environ.get(CONFIG_ENV_VAR) or DEFAULT_CONFIG).expanduser()
    if not config.exists():
        return _skip(f"config not found: {config} (set ${CONFIG_ENV_VAR})")

    # The hook never creates a DB: an empty one at the default path would be
    # served as an empty catalog by :9113.
    db = Path(os.environ.get(DB_ENV_VAR) or DEFAULT_DB).expanduser()
    if not db.exists():
        return _skip(f"registry db not found: {db} (set ${DB_ENV_VAR})")

    cmd = [binary, "autodiscover", "--now", "--project", PROJECT,
           "--trigger", TRIGGER, "--retry-locked", RETRY_LOCKED,
           "--config", str(config), "--db", str(db)]

    log = LOG_PATH.expanduser()
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "ab") as fh:
            subprocess.Popen(
                cmd,
                # $HOME, not the committing worktree: a linked worktree may be
                # removed while the scan is still going, and a dead cwd kills
                # the child on some syscalls.
                cwd=os.path.expanduser("~"),
                start_new_session=True,      # os.setsid -- survives the commit
                stdin=subprocess.DEVNULL,
                stdout=fh, stderr=fh,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        return _skip(f"could not start {BIN_NAME}: {exc}")

    # Told to the committer -- human or agent -- because the CLI is NOT live
    # yet. The old section 2 made it live silently.
    print(STARTED_LINE, file=sys.stderr)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
