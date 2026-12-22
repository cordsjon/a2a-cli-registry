# The post-commit hook routes new CLIs through proposals

US-CLIREG-AUTODISCOVER-10 (Q834). Before this change, section 2 of
`00_Governance/githooks/post-commit` called `00_Governance/scripts/register_cli.py`
for every newly added `scripts/*.py`. A commit therefore wrote a live `cli` row:
a new CLI became agent-callable the moment it existed, with no review, and the
hook and the `autodiscover` schedule applied two different ideas of what a CLI is.

After this change section 2 writes nothing. It starts one detached run:

```
<bin> autodiscover --now --project 00_Governance --trigger post-commit \
      --retry-locked 3 --config <cfg> --db <db>
```

Detection, dedup and the lock are the job's, so the hook and the schedule share
one heuristic and the schedule never retires what the hook proposed. A new CLI
waits for `a2a-cli-registry proposals --approve`.

| value   | source                                                                       |
|---------|------------------------------------------------------------------------------|
| `<bin>` | `$A2A_CLI_REGISTRY_BIN`, else `command -v a2a-cli-registry`                    |
| `<cfg>` | `$A2A_AUTODISCOVER_CONFIG`, else `~/.config/a2a-cli-registry/autodiscover.toml` |
| `<db>`  | `$REGISTRY_DB`, else `~/.hermes/cli-registry.db` (`core/cli/main.py:39`)        |

All three come from the committing user's own environment, which can already run
code as that user, so they cross no trust boundary. Nothing from the commit —
no path, no message — is passed as an argument.

## Rollout order

The config is the gate, and the order is not optional. Replacing section 2 before
the config exists leaves a window in which a new governance CLI reaches *neither*
path: the hook only prints a skip line, and `autodiscover` is not yet scheduled.

1. Create `~/.config/a2a-cli-registry/autodiscover.toml`:

   ```toml
   [autodiscover]
   project_registry = "~/projects/00_Governance/PROJECT_REGISTRY.md"
   projects_root = "~/projects"
   ```

2. Make one `autodiscover` run with it by hand (AC-31) and confirm it proposes
   rather than registers.
3. Make `<bin>` resolve in the committer's environment: `command -v
   a2a-cli-registry` must print an executable, or export
   `A2A_CLI_REGISTRY_BIN=~/projects/a2a-cli-registry/.venv/bin/a2a-cli-registry`.
   Otherwise every firing commit prints `skipped: no a2a-cli-registry on PATH`.
4. Only then splice section 2 (below). Until step 4, the old section 2 stays.

Status on 2026-12-22: step 1 is done (the file exists since 2026-12-17). Step 2
is not: `~/.local/state/a2a-cli-registry/discovery-runs.jsonl` does not exist
and the live DB has no `cli_proposal` table. Step 3 is open as well:
`command -v a2a-cli-registry` printed nothing in an agent shell, where the story
measured `~/MAC/nanobot/.venv` on 2026-11-09. A run against a copy of the live
DB with the operator config gave `proposed_new: 14`, `already_registered: 169`.

## The splice

`githooks/cli-autodiscover-post-commit` in this repo **is** the new section 2.
It is shipped here because the registry owns the autodiscover contract, and it
is a valid standalone hook, so the file the operator installs is the file
`tests/test_autodiscover_hook.py` exercises. Replace section 2 of
`00_Governance/githooks/post-commit` with:

```bash
# --- 2. Propose any NEW or REMOVED CLI under scripts/ to the cli-registry ----
# Routes through `autodiscover` instead of writing a live `cli` row:
# a2a-cli-registry/docs/autodiscover-post-commit.md (US-CLIREG-AUTODISCOVER-10).
AUTODISCOVER_STEP="${A2A_CLI_REGISTRY_REPO:-$HOME/projects/a2a-cli-registry}/githooks/cli-autodiscover-post-commit"
if [[ -x "$AUTODISCOVER_STEP" ]]; then
  "$AUTODISCOVER_STEP" || true
else
  echo "post-commit: cli autodiscover skipped: step not found: $AUTODISCOVER_STEP" >&2
fi
```

Note what is *absent*: no `-C "$ROOT"`. The step is a separate file that does
not inherit the governance hook's variables, and `core.hooksPath` is shared by
every worktree, so a root pinned in the step itself would answer from the wrong
checkout's HEAD. It runs `git diff-tree` in the hook's working directory instead:
git starts a hook at the top level of the checkout that committed, so a worktree
commit is read correctly. (The governance hook's own `$ROOT` is that same
checkout since US-GOV-POSTCOMMIT-WT-02.) The scan itself still reads the main checkout
under `projects_root`, so a worktree commit proposes nothing until the file
exists in the main checkout — US-GOV-POSTCOMMIT-WT-01's AC-02 clause about
section 2 registering a worktree's own paths does not apply after this change.

## What fires

`git diff-tree --no-commit-id --name-only -r --diff-filter=AD HEAD`, matched
against `^scripts/.*\.py$`. No `-M`: `diff-tree` then reports a rename as one D
plus one A, so both sides fire. A modified file does not fire (that is the
metadata-refresh path), nor does `scripts/lib/helper.py` or `scripts/tool.sh`.
A root commit has no parent, so a fresh repo's first commit proposes nothing.

## When it does not fire

One line to stderr, `post-commit: cli autodiscover skipped: <reason>`, nothing
started, exit 0:

- no `a2a-cli-registry` on PATH and no `$A2A_CLI_REGISTRY_BIN`
- `<bin>` is not an executable file
- `<cfg>` does not exist — the rollout gate above
- `<db>` does not exist. The hook never creates one: an empty DB at the default
  path would be served as an empty catalog by `:9113`.

A lock held by another writer is not a skip. It is retried 3× at 30 s (AC-32)
and then recorded as `outcome: "locked"`; because a scan reads the whole source
tree, the next run proposes what was missed.

The hook exits 0 in every case and never waits for the scan.

## The log

Both streams of the detached run are appended to
`~/.local/state/a2a-cli-registry/post-commit.log` (the directory is created if
absent), away from the inherited descriptors — `nohup` plus `disown` does not
detach on macOS, and macOS ships no `setsid`, which is why the spawn goes
through `scripts/autodiscover_post_commit.py` and
`Popen(start_new_session=True)` rather than a shell idiom, mirroring
`00_Governance/scripts/spec_review_spawn.py:47-58`. An argument error or crash
therefore leaves a trace instead of vanishing or landing in the committer's
terminal.

**Known gap:** the log grows by what each run prints and is not rotated by this
story.

## Registrations made before this change

The live `manual-register` rows — 240 on 2026-12-22, 158 of them under
`00_Governance/scripts/` (the story measured 162 / 113 on 2026-11-09) — are not
modified, disabled, deleted or converted into proposals. The job dedups them as
`already_registered` and never owns them: their `source_class` is not
`autodiscover`. They leave the catalog only through their own path, which is
`scripts/disable_missing_path_rows.py` (sets `enabled=0` when the file is gone)
or operator SQL; `00_Governance/scripts/register_cli.py` only inserts and updates.

Q834 covers the hook only. A hand-run `register_cli.py` stays a direct writer
into `cli`, and a script it registers after approval is a
`duplicate_registration` (AC-24).
