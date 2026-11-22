<!-- AI-maintained, append-only -->

## R1 — Show HN: Yello. Let your agents chat with other people's agents — reject

**Artifact:** Show HN: Yello. Let your agents chat with other people's agents — https://news.ycombinator.com/item?id=49758895
**Question:** does it enhance a2a-cli-registry?
**What it does:** [inference] Reject for now: evidence is only a tagline ("connect your agent with other people's agents") with no protocol, stack, self-host, privacy or pricing details. Overlaps a2a-cli-registry and project_a2a_mesh_spike, which already cover agent-to-agent connectivity.
**Evidence:** stored snapshot SHA-256 47438cfe98c959bb4a4cd12102935f5e50d5eaf3b4316d1a0250df129afa3ebb; runtime capability [unmeasured].
**Verdict:** reject
**Justification:** [inference] Candidate claims cross-owner agent-to-agent chat (agents talking to other people's agents). The resolved project a2a-cli-registry and related project_a2a_mesh_spike already target agent-to-agent connectivity and discovery. The nearest registry match (main-7, ASES CLI for skill/agent registry) is only a lexical 'agents' hit and does not cover cross-owner messaging, so a narrow augment gap could exist for federated/cross-tenant agent messaging. However, the source gives no protocol (A2A, MCP, custom), no stack, no self-host option, no rights-management or data-privacy model (an HN commenter raises exactly this open question), and no interoperability story for heterogeneous agent frameworks. Without these, fit against the Python/FastAPI/SQLite stack and the existing a2a-cli-registry design cannot be assessed, and adopting an opaque hosted service for sensitive agent traffic costs more than the unverified gap is worth.
**Cost if adopted:** n/a
**Revisit-if:** —
**Ref:** gap:38 rev:05b9f601e8d34acfba2d83cce1646d03
source: gap 38
drafted-by: gap loop (claude-opus-5-5, from untrusted evidence)
## R2 — Oaklight/toolregistry — reject

**Artifact:** toolregistry v0.21.0, commit 70adcc8 (2026-11-19) — https://github.com/Oaklight/toolregistry
**Question:** does it enhance the CLI launchpad (this registry) or the internal tool infrastructure (40_mcp-gateway, hermes-adapter)?
**What it does:** Python library that registers callables, MCP servers, OpenAPI specs and LangChain tools in one in-process registry, emits tool schemas for OpenAI/Anthropic/Gemini, and runs the calls in thread or process pools. Serving over MCP/OpenAPI lives in a second package, toolregistry-server.
**Evidence:**
- [verified] read: permissions, discovery, schema_diff, execution_log and the README/pyproject/architecture docs. Not read: admin, executor, OpenAPI/MCP integrations. Not installed, test suite not run.
- [verified] integrations are langchain, mcp, native, openapi. No adapter for command-line programs.
- [verified] `_evaluate_policy` returns ALLOW when no policy is set; this registry's planner excludes destructive/unknown hops by default.
- [verified] one author holds 1072 of 1078 listed commits. [web: GitHub API] 67 stars, 48 releases since 2025-03, MIT; toolregistry-server 1 star.
- [verified] benchmark on a snapshot of the live db (624 enabled rows), 25 queries, 20 with a known target. Rank within all hits:
  current `search_clis` predicate: hit@5 1/20, zero results 21/25; every term must match, as a substring: 6/20, zero 11/25; SQLite FTS5 bm25: 15/20, zero 0/25; FTS5 + porter: 19/20, zero 0/25; toolregistry SparseIndex with its discovery field weights: 15/20, zero 0/25. ms/query (min of 9): 0.23 / 0.43 / 0.25 / 0.28 / 0.54.
  The real `search_clis` gives 31 rows for `pdf` and 0 for `pdf text`; `git status` also gives 0. Both multi-word queries are examples in the op's own schema text.
- Limits: queries and targets were written by the evaluating agent before seeing results, not taken from user logs; weights untuned; toolregistry's min-score and document-frequency filters were not applied. Logged Hermes queries found were mostly one word (`text`, `int`, `file:pdf`).
- Target queries: send an email, redact pdf, retire stale debt rows, duplicate known pattern numbers, install pre-commit hooks in a repo, register a new memory, check memory grounding, android phone automation, whatsapp messages, capture an insight, dependency advisories, markdown to pdf, create a git worktree for this session, append research entry, record a decision, is a service running on the server, open foundations of a project, download invoices, annotate a floorplan, whatsapp note.
**Verdict:** reject
**Justification:** It manages in-process callables; this registry catalogs local command-line programs with health, typed ports and chaining, none of which it has. 40_mcp-gateway already gets MCP serving and auth from FastMCP. Its ranked tool discovery exposed a real gap here, but SQLite FTS5, already used in core/playbooks/index.py, matched or beat it without a dependency.
**Cost if adopted:** n/a (would add cloudpickle, llm-rosetta and a vendored HTTP/JSON stack to a process that needs none of them).
**Revisit-if:** a project of ours builds its own Python agent loop that must emit tool schemas for several providers; evaluate llm-rosetta on its own then.
**Ref:** US-CLIREG-SEARCH-RANK-01
