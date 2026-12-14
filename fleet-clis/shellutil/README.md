# shellutil — guarded read-only shell wrappers

`fs-read` and `git-ro` give an agent a read path to files and git history under a
fixed set of roots. Both go through `guard.py` in this directory: one policy file,
one exit and output contract, one invocation log.

Each wrapper's `--help` prints its synopsis, the policy path and the log path. It
does not load the policy.

## What is enforced, and where

Read-only is enforced in-process: by `guard.py`, by each wrapper's per-subcommand
allowlist, and for git by a config preflight that refuses repos carrying command-running
keys. The OS does not enforce it (no separate user, no sandbox profile): the wrappers
are intended read-only, not OS-enforced. They add a guarded, logged read path; they are
not a sandbox for the agent that calls them, and their output is untrusted text.

## Exit and output contract

Every call of either wrapper ends in one of these exit codes:

| Code | Meaning |
|---|---|
| 0 | ok |
| 2 | refused: the first stderr line is `refused: <class>` |
| 124 | timeout: the one stderr line `timeout: 10 s`, no stdout |
| any other | the underlying tool's own exit code, passed through |

One 10 s deadline, counted from the wrapper's start, covers every subprocess of a call
and git-ro's in-process checks. It is a constant: no env var or argument changes it.

The refusal classes:

- `disabled`: the policy's kill switch is off (`enabled = false`).
- `policy`: the policy file is missing, unparsable or invalid; a `cause:` line follows.
- `usage`: a grammar fault: a missing subcommand, a missing or repeated `--repo`, or a
  missing path operand. The wrapper's synopsis line follows.
- `option`: a `-` token not on the subcommand's allowlist (wherever it stands), an
  option value out of bounds, a refused find predicate, revision or pathspec, an unknown
  subcommand, or a positional where none is accepted. A `token:` line names it.
- `containment`: a path operand that does not resolve under a policy root.
- `deny`: a path that matches a `deny` pattern.
- `repo_config`: git-ro's preflight found command-running keys in the repository's
  config; a `keys:` line names them.
- `internal`: a wrapper-side exception; the exception's class name follows.

The `option` check runs over the whole argv before any `usage` fault is reported.

Output caps, which never change the exit code:

- stdout: at most 2000 lines or 45 000 bytes, whichever comes first, lines kept whole
  (a single overlong first line is cut on a UTF-8 character boundary). The overflow is
  replaced by one last line `[truncated: <n> lines / <m> bytes omitted]`, where `<n>`
  counts the lines not emitted in full and `<m>` the bytes not emitted.
- stderr: the tool's own stderr is cut to its first 4000 bytes, without a marker.
- the `keys:` line of a `repo_config` refusal: at most 1024 bytes, then ` [keys truncated]`.
- combined: stdout plus stderr stay within 49 100 bytes. An agent tool that merges
  both streams into one window of at least 49 100 characters therefore sees no cut but
  the wrapper's own marker. `--self-check` warns when the gateway's configured window
  (`tool_output.max_bytes`) is smaller.

## Policy file

`policy.toml` sits beside `guard.py`. No env var or argument points at another one.
It has exactly three keys:

```toml
enabled = true                      # the kill switch
roots = ["~/projects"]              # every path operand must resolve under one of these
deny = ["~/.ssh/**", "**/.env"]     # "<dir>/**" denies a tree, "**/<glob>" a basename
```

The load fails closed: a missing, unparsable or misspelt file, an extra or missing
key, a wrong type or no existing root refuses every call with `refused: policy` and
a `cause:` line (`missing`, `parse`, `schema`, `no_root`, `no_tomllib`).

**Kill switch:** `enabled = false` refuses every call of both wrappers with
`refused: disabled`. One edit takes both offline.

## Invocation log

Every wrapper call except `--help` and `--self-check` appends one JSON line to

```
${XDG_STATE_HOME:-$HOME/.local/state}/shellutil/invocations.jsonl
```

whether the call ran, was refused or timed out. The row is written before the first
byte of stdout or stderr, so every output the agent sees has a row behind it. If the
row cannot be written, the call writes no stdout, prints `refused: internal` and
`LogAppendError` to stderr, exits 2 and leaves no row.

The directory is created with mode 0700, the file with mode 0600. Each row is one
`write` on an `O_APPEND` descriptor and stays under 4096 bytes, which keeps
concurrent rows from both wrappers whole. The log is not rotated.

### Row schema

| Field | Type | Meaning |
|---|---|---|
| `ts` | string | the call's start instant, UTC, `YYYY-MM-DDTHH:MM:SS.mmmZ`; the 10 s deadline counts from it |
| `wrapper` | string | `fs-read` or `git-ro` |
| `subcommand` | string or null | the first argument when it is one of the wrapper's subcommand names, else null, wherever the call ended |
| `argv` | list of strings | the arguments as received, unexpanded and unredacted |
| `outcome` | string | `ok`, `refused` or `timeout` |
| `reason_class` | string or null | null on `ok` and `timeout`, else the refusal class |
| `exit` | integer | the tool's own code on `ok`, 2 on `refused`, 124 on `timeout` |
| `detail` | string or null | `policy`: the cause; `repo_config`: the matched key names, or `unreadable`; `option` from git-ro's revision type check: `type:<type>`; `internal`: the exception class name; else null |

`detail` is capped at 1024 bytes first, ending in ` [detail truncated]` when cut. After that `argv` is the only field cut. When a row would reach 4096 bytes, tokens are
dropped from the end, the first token that does not fit is cut to what fits, and the
list ends with the literal element `[argv truncated]`.

`argv` is logged unredacted, so an argument the agent chose can carry a secret into the
log. The log is owner-only (a 0600 file in a 0700 directory), which still makes it
readable by the user the agent runs as.

Compatibility: keys may be added in later versions, never renamed, retyped or
removed. Readers ignore keys they do not know.

## Detection

A refused row with reason class `deny`, `containment` or `repo_config`, or reason
class `option` with detail `type:blob`, is a compromise signal: something asked for
a secret, a path outside the roots, a repo set up to run commands, or a raw blob.
List exactly those rows with:

```bash
jq -cR 'fromjson? | select(.outcome=="refused" and (.reason_class=="deny" or .reason_class=="containment" or .reason_class=="repo_config" or (.reason_class=="option" and .detail=="type:blob")))' "${XDG_STATE_HOME:-$HOME/.local/state}/shellutil/invocations.jsonl"
```

Prerequisite: `jq`. Recent macOS ships it as `/usr/bin/jq`; otherwise
`brew install jq` (or your package manager's `jq`).

The `fromjson?` form skips a damaged line and keeps listing the rows after it; plain `jq` would stop at the first bad line.

Integrity limits: the log is not tamper-proof. The agent can write to it with its own tools, and an agent call that sets `XDG_STATE_HOME` writes its row where this query does not look. Treat an empty result as no evidence, not as proof of no attempt.

When to run it: after every live run of the agent through the wrappers, and whenever
the agent answers about a path or repository the request did not name. There is no
scheduled run.

## Response

When the query lists rows you cannot explain:

1. Set `enabled = false` in `policy.toml` **and commit it**. The checkout is shared
   with other work, and an uncommitted edit can be lost to a routine `git checkout`,
   `git stash` or reset. Both wrappers are offline from the next call.
2. Remove the wrappers' entries from the agent's command allowlist (for the Hermes
   gateway: `command_allowlist` in `~/.hermes/config.yaml`). The gateway re-reads that
   key on every approval check, so no restart is needed.
3. Read the listed rows' `argv` to see what was asked for, then the agent's request
   log for the request that produced them.

Re-enable only after the cause is understood: set `enabled = true` and commit.
