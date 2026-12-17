"""Autodiscover: propose CLIs, never register them.

One module per phase so each has a single reason to change:

    config.py      TOML + project-registry parsing, project-name check
    scan.py        candidate files, AST-only detection, metadata, sha256
    audit.py       discovery-runs.jsonl append, retention, starvation header
    reconcile.py   state transitions computed from one read under the lock
    proposals.py   the review verbs; the only writer of a `cli` row
    run.py         orchestration: scan -> non-blocking lock -> reconcile -> audit

The invariant the whole package exists to hold: a scan NEVER writes a `cli`
row. Detection produces `cli_proposal` rows, which no catalog, MCP, A2A or
HTTP surface reads. Only `proposals --approve`, run by a human at a terminal,
turns one into something an agent can call.
"""
