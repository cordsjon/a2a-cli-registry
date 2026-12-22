# `goal_actions` Dimension — Planner Redesign (SPUN OUT of VOCAB-01)

**Date:** 2026-07-12
**Status:** Design — PLAN-READY as of 2026-07-12 ~15:30 CEST: the §2.2 blocking question was
resolved by the AC-01 brainstorm (user decision: **retag**, see §2.2), and the 6th Codex
pass's three findings (error contract, two wording contradictions) were folded same day.
SPUN OUT into its own ticket (2026-07-12) after 5 Codex grounding passes.
The parent ticket US-CLIREG-PLANNER-SIDEEFFECT-VOCAB-01 was **split**: its §2.2-independent
slice (AC-02 send_mail reachability + AC-03 seed_anthropic_index backfill) ships separately
(see `2026-07-12-vocab01-sideeffect-reachability-slice.md`); the entire `goal_actions`
dimension (§2.2–§2.8, AC-04/AC-05) lives here. It was NOT plan-ready at spin-out; the §2.2
resolution (below) and the 6th-pass contract fixes made it plan-ready on 2026-07-12.

**Codex pass ledger (7 passes):**
- **7th pass (2026-07-12, narrow confirm of the 6th-pass folds):** CONFIRMED the ValueError
  transport contract (ops_registry.py:37 / mcp/server.py:36 / a2a.py:20), the adapter
  routing rule, hard-error-vs-pass-through consistency, and both wording fixes. Two
  residual nits, folded same day: integrity-check ownership unified on the PLANNER
  (§2.2/§2.7/§3 now agree; wrapper only threads), and the pass-through exception named
  `PlannerStructuredError` (§2.8, test (n) asserts exact type + verbatim message).
- **6th pass (2026-07-12, post-decision):** VERIFIED the retag's factual basis (sole-carrier
  probe; zero live `cliedge` rows touch `send_mail`; no consumer depends on its `notify`
  tag) and test (k)'s no-chain semantics (valid verb + zero terminals returns `[]` at
  queries.py:164 — well-defined, distinct from unknown-verb). Initial verdict
  NOT-PLAN-READY on three items, all folded same day: (5) multi-match error contract
  cross-boundary (now a `ValueError` + pass-through rule, §2.2/§2.8, test (n)); (6)
  "disjointness again sufficient" wording contradiction (fixed — necessary-not-sufficient
  stands); (7) status-line contradiction (fixed). Durability caveat accepted: populate.py
  delete+recreate means a future enriched feed can restore `notify,send`; fails closed.
- CONFIRMED sound: §2.6 compound-goal start gate, §2.7 slug-scoped final-position auth
  (4th pass), §2.8 adapter decode + one-shot reinference (5th pass — empirically verified the
  structured payload survives in `content[0].json` before flattening, retry bounded to one).
- **RESOLVED 2026-07-12 (AC-01 brainstorm, user decision): §2.2 action→verb matching.**
  Previously refuted twice: attempt 1 (disjoint map values) and attempt 2 (rarer-tag
  tie-break) both fail because in the LIVE registry (`~/.hermes/cli-registry.db`)
  `send_mail`=`notify,send` is the SOLE carrier of BOTH `send` and `notify` — rarity is a
  1–1 tie. The brainstorm's live probe showed the ambiguity population is exactly ONE row
  (of 475 CLIs, `send`:1, `notify`:1, `webhook`:0, `persist`:0 — `send_mail` is the sole
  carrier of ANY map tag), so any runtime disambiguation mechanism would generalize from
  n=1. **Decision: retag the data** (drop `notify` from `send_mail.intent_tags`) and make
  any multi-match a hard error; no runtime resolution logic at all. Full rule in §2.2.

> NOTE: the `registry.db` in THIS repo is a DIFFERENT dataset (474 CLIs, no `send_mail`, 3
> `notify` CLIs) than the live `~/.hermes/cli-registry.db` the adapter plans against. Ground
> all `send_mail`/tag-rarity claims against the LIVE DB — an earlier fold conflated the two.
**Repos touched:** `a2a-cli-registry` (planner, ops schema, tests), `hermes-adapter` (tag inference, discovery, tool schema, planner call, bypass guard)

---

## 1. Why this ticket was re-scoped

The ticket was filed on a premise that live inspection (2026-07-12) partly disproved. A
Codex grounding review confirmed the corrections and surfaced a deeper structural blocker
than originally understood. The evidence:

### Confirmed corrections to the original premise
- **AC-02 "email never matches external" is stale.** `send_mail`'s row is
  `notify,send | text | text | external | declared`. `core/planner/search.py::_hop_excluded`
  applies the side-effect-TERM gate only to **inferred** side-effects (the
  `_CONFIDENCE_RANK >= 1` loop, search.py:67-69); `send_mail` is `declared`, so no
  term mismatch excludes it. Live probe: `_hop_excluded(send_mail, {})` /
  `{'email'}` / `{'external'}` all return `False`. It's reachable whenever
  `goal_inputs` intersects its `input_types='text'`; the original AC-02 probe used
  `goal_inputs=[]`, which structurally selects only no-input CLIs (search.py:97-100)
  and so could never select it. (Codex: VERIFIED. Attribution nit — the planner
  mechanism landed in `3a78aa8`; `f856628` is documentation-only.)

- **`seed_anthropic_index` is not a text producer.** Real impl
  (`75_Coaching/10_Consulting/syllabus-2.0/seed/seed_anthropic_index.py`): consumes two
  `Path` args (`--v2-db`, `--task-pct-csv`), writes a SQLite table, and `main()`
  discards the `stats` dict returning 0 — **no stdout data**. Its true side_effect is
  `writes-fs`, not the DB's `none`. It cannot hand off to a downstream hop.

### The deeper blocker Codex surfaced (the real work)
A compound side-effect goal ("produce a report **and** email it") is unplannable today,
for two independent reasons:

1. **Term collapse.** Tag inference (`_TAG_INFER_SYSTEM`, cli_registry.py:490-494)
   instructs the model to put `text` in `goal_outputs` as a *confirmation placeholder*
   for action goals and the action term in `side_effects`. So the produce-hop and the
   action-hop share the single `goal_outputs='text'` term.

2. **Terminal short-circuit.** `plan_chain` accepts a path as terminal the moment
   `_slug_produces(tail) & goal_out` (search.py:112-115). With `goal_out={text}`, the
   first text producer terminates the chain; `send_mail` is never appended. Codex probe:
   an explicit `producer→send_mail` text edge still returned only `[['producer']]`.

3. **No incoming edges to `send_mail`.** Edge formation (edges.py:30) down-weights bare
   hub types (`text`,`json`) — a `text` edge forms only when `from_tags & to_tags` is
   non-empty. No text producer shares `send_mail`'s `notify`/`send` tags, so live
   `incoming_send_mail = 0`. Even without short-circuit, no chain *reaches* send_mail.

**Conclusion:** AC-04/AC-05 require a planner + edge-semantics change, not a config tweak.
Per user decision (2026-07-12), the full redesign lives in this one spec.

---

## 2. Design: the `goal_actions` dimension (tag-keyed, revised)

Model the action as its own goal dimension, distinct from the produced artifact, and
match action terminals by their **intent tags**, not their side_effect enum. The second
Codex pass refuted enum-based matching (`email`/`notify`/`webhook` all collapse to
`external`; `file_write` matches all 32 live `writes-fs` CLIs) — the side_effect enum
says *how dangerous* a hop is, not *what action* it performs. Intent tags carry the
action identity: live `send_mail` is uniquely tagged `notify,send`.

### 2.1 Data-flow change
Tag inference emits three lists instead of overloading two:
- `goal_inputs` — capability tags the user already has (unchanged).
- `goal_outputs` — the **produced artifact only** (e.g. the report `text`). For a pure
  action goal with no artifact, this MAY now be empty (see §2.5 back-compat + plumbing).
- `goal_actions` — the terminal action verb(s) the goal demands (e.g. `email`). NEW.
  These are **intent-tag terms**, matched against terminals' `intent_tags`.

### 2.2 Action → required-intent-tag map (tag-keyed, max-one-verb-per-terminal)
The action verbs are matched to terminal intent tags via a single shared dict. Codex's 3rd
pass found that overlapping tag sets re-introduce ambiguity: if `webhook` includes `notify`,
then `send_mail` (tagged `notify,send`) falsely satisfies `webhook`. Pairwise-disjoint tag
sets are necessary but **NOT sufficient** — see the 4th-pass correction below:

```
_ACTION_REQUIRES_TAG = {
    "email":      {"send"},       # send_mail carries notify,send -> 'send' is its
                                  #   discriminating tag ('notify' is shared vocabulary)
    "notify":     {"notify"},     # a pure-notification terminal (none live today)
    "webhook":    {"webhook"},    # requires the specific 'webhook' tag, NOT 'notify'
    "file_write": {"persist"},    # a fs-writing terminal tagged 'persist' (none live today)
}
```

A terminal satisfies action `a` iff `_ACTION_REQUIRES_TAG[a] & terminal.intent_tags` is
non-empty.

**4th-pass fix — the invariant is per-TERMINAL, not per-map-value (Codex REFUTED the
disjoint-values claim).** The 3rd-pass text asserted "no two map values share a tag, so no
terminal matches two verbs." That inference is false: map-value disjointness does not stop a
single *multi-tagged* terminal from satisfying multiple verbs. Live counter-example —
`send_mail`'s row is `intent_tags='notify,send'` (verified against `registry.db`,
2026-07-12), so it matches BOTH `email` (via `send`) AND `notify` (via `notify`) even though
`{send}` and `{notify}` are disjoint. A future `notify` goal would then route to `send_mail`,
sending mail for a notification request — a real mis-route the moment a `notify` goal is
issued (latent only because no `notify` goal is emitted today).

The correct invariant is **max-one-verb-per-live-terminal**: for every live terminal T,
`len([a for a in _ACTION_REQUIRES_TAG if _ACTION_REQUIRES_TAG[a] & T.intent_tags]) <= 1`.
This is a runtime assertion over ACTUAL tags (not a property of the map alone), and it is the
test that would have caught the send_mail double-match.

**DECIDED 2026-07-12 (AC-01 brainstorm, user decision): retag the data; multi-match is a
hard error. No runtime disambiguation logic.** The earlier draft preferred a match-time
specificity rule (rank verbs by the rarer required tag), but the live-DB probe collapsed its
premise: its "3 live CLIs carry `notify`" figure came from the REPO `registry.db`; in the
LIVE `~/.hermes/cli-registry.db` (475 CLIs) `send_mail` is the SOLE carrier of ANY map tag
(`send`:1, `notify`:1, `webhook`:0, `persist`:0), so rarity is a 1–1 tie (Codex-refuted) and
any runtime mechanism would be calibrated against a population of ONE. The decided design:

1. **Retag (the fix).** Backfill `send_mail.intent_tags` `'notify,send'` → `'send'` in the
   live DB (backup first, row-count-asserted UPDATE, re-read verify — same runbook as AC-03).
   The row then matches only `email`. Note (6th-pass fix): map-value disjointness remains
   NECESSARY but NOT sufficient — the retag makes the *current live population* satisfy the
   per-terminal invariant; the invariant test stays the guard, not the map property.
   Durability (6th-pass grounding): `send_mail`'s cli row is `source_class='cli_audit'`,
   `catalog_path='reconstructed-from-db'`, and no `send_mail` entry exists in
   `~/.hermes/cli-registry-enrich-cache.json` — so today the DB row is the operative source
   of truth. BUT population deletes + recreates capability rows from feed data
   (populate.py:55-57), so a future enriched feed CAN restore `notify,send`; the plan-time
   integrity check + invariant test then fail closed (loud RED, no mis-route) — they do not
   prevent the overwrite, and that is accepted.
2. **Matching rule (deterministic, no resolution step).** A terminal satisfies action `a`
   iff `_ACTION_REQUIRES_TAG[a] & terminal.intent_tags` is non-empty. If any terminal in the
   computed action-terminal set matches MORE than one verb, that is a **hard integrity
   error** — never a silent pick via priority or specificity. **Error contract (6th-pass
   fix — both transports structure only `TypeError`/`ValueError`, mcp/server.py:38 /
   a2a.py:22, so an `AssertionError` would escape unstructured):** the PLANNER
   (`core/planner/search.py::plan_chain`) performs the check while computing
   `action_terminals` (single owner — consistent with §2.7 and the §3 component table;
   7th-pass fix, the earlier wrapper-owner wording was contradictory) and raises
   `ValueError("action verb integrity: terminal '<slug>' matches multiple verbs [<a1>, <a2>]")`.
   The ValueError propagates unchanged through the `queries.py` wrapper, and the transports
   structure it via their existing `except (TypeError, ValueError)` paths (7th-pass
   CONFIRMED against ops_registry.py:37 / mcp/server.py:36 / a2a.py:20).
   Adapter behavior: this payload does NOT match the unknown-verb shape, so the §2.8 decode
   routes it to **pass-through** — a typed, message-preserving raise with ZERO corrective
   reinference (reinference cannot fix registry data). Contract test (n) in §5.
   Rationale for no resolution mechanism: a global priority order or per-slug override map
   would encode today's single example as universal law; deferring the mechanism until a
   real second multi-tagged terminal exists means the decision is made against data, not
   an n=1 guess. Rejected alternatives (recorded for the future RED case): static per-verb
   priority (`email > notify`, mis-resolves a future pure notifier that also carries
   `send`), per-slug `_TERMINAL_VERB_OVERRIDE` map (slug-keyed code that drifts from the
   live DB).

The **invariant test** asserts max-one-verb-per-live-terminal over the live tag set (NOT
merely pairwise-disjoint map values), and FAILS on the current `send_mail` row until the
retag lands. This test is RED-first: it reproduces the double-match, then the retag makes it
green — and it remains the permanent tripwire that forces a fresh mechanism decision if a
future terminal (or a feed re-run reintroducing `notify`) ever double-matches.

Live check (post-retag): `email → {send}` matches `send_mail` and nothing else;
`webhook → {webhook}` and `notify → {notify}` match zero live terminals (correctly — none
exist yet; a `notify` goal plans no chain rather than mis-routing to mail). An action verb
absent from the map is a **hard inference-validation error** (one retry, then ValueError) —
never silently dropped, never routed to a wrong terminal.

> Trade-off: keying `email` on `send` alone (dropping `notify`) means a future
> notification-only mail CLI tagged `notify` but not `send` would not match `email`. That's
> the correct bias — an `email` goal should reach a *sending* terminal, and `notify` stays
> reserved for the distinct `notify` action. Revisit the map when a second `external`
> terminal is registered (the map is the single place to update).

**Revisit check RUN 2026-12-21 (US-CLIREG-GOALACTIONS-02 AC-02).** Live
`~/.hermes/cli-registry.db`, 762 `cli` rows, 584 slugs with capability rows. Before:
`email → {irc, send_mail}` (a pure `email` goal could plan `['irc']`), `notify →
{balance_alert_notify, codex_ntfy_bridge, sendmail_cli}`, `webhook → {}`, `file_write →
{ingest_prompts, ingest_prompts-2, register}`. The map stays unchanged. The data was
retagged instead, by the §4 operator-note procedure: backup
`cli-registry.db.bak-20261221-184641-pre-goalactions02-retag`, one transaction per slug,
each asserting 1 affected row = the census row count, and `provenance='manual'` so a feed
re-run cannot restore the old tags.
- `irc`: `search,tail,send` → `search,tail`. It sends IRC channel messages, not mail.
- `sendmail_cli`: `send-email,attach-file,notify` → `send-email,attach-file`. A `notify`
  goal plans no mail.

After: `email → {send_mail}`, `notify → {balance_alert_notify, codex_ntfy_bridge}`,
`webhook → {}`, `file_write → {ingest_prompts, ingest_prompts-2, register}`, pinned exactly
by `test_action_terminal_sets_pinned_live`. That test is meant to go red when a new carrier
of a map tag is registered. Re-run this check then, and update the pin only after deciding.
Re-run 2026-12-22 before landing: 762 `cli` rows, 612 slugs with capability rows, `irc` and
`sendmail_cli` one capability row each, all four sets unchanged.

- **`notify` keeps `balance_alert_notify`.** It does email, through `sendmail_cli`, but only
  a fixed DeepSeek balance alert to the fixed operator address (`DEFAULT_TO`), next to a
  macOS notification. It takes no recipient, subject or body from the caller, so a
  `notify` goal cannot make it carry a planned artifact to a mailbox. It is a notifier whose
  channels include mail, not a mail terminal. Assumed and logged in `DECISIONS.md`.
- **`file_write` carriers are justified, not retagged.** All three are `writes-fs`, tagged
  `persist`, and write only local state: `ingest_prompts` / `ingest_prompts-2` persist
  classified transcript rows into a local SQLite DB, and `register` records a poster HTML
  file into poster-engine history and optionally copies it into the output dir. That write
  is exactly what a `file_write` goal asks for. §2.7 self-authorisation stays slug-scoped and
  final-position only, so none of them can be passed through as an intermediate hop, and
  none reaches outside the host.

### 2.3 Artifact-vs-confirmation resolution (Codex REFUTED the naive predicate)
Codex's fatal finding: `send_mail` both consumes AND outputs `text`, so a naive
`produces goal_out` test lets a one-hop `send_mail` satisfy `goal_out=text` even when
`text` meant the report artifact. Resolution: **the artifact hop and the action hop must
be distinct path positions.** The terminal predicate becomes:

- `artifact_met = (not goal_out) or any(hop BEFORE the final hop produces goal_out)`
- `action_met  = for every a in goal_actions, the FINAL hop's intent_tags satisfy a
                  (per §2.2) AND the final hop is NOT the sole artifact producer`
- A path is terminal iff `artifact_met AND action_met` (when `goal_actions` non-empty).
- When `goal_actions` is empty, the rule is exactly today's (`any hop produces goal_out`),
  byte-identical — the new clauses are gated behind non-empty `goal_actions`.

So a compound goal REQUIRES ≥2 distinct hops: a producer emits `goal_out`, then a
tag-matched terminal acts. A single dual-capable CLI does NOT short-circuit a compound
goal (the artifact must come from an earlier hop). This removes the §2.3 ambiguity the
first draft's "one CLI both produces and acts" clause created.

### 2.4 Terminal short-circuit edit (search.py:112-116)
The current unconditional `continue` after appending a candidate (search.py:114) prevents
expansion from any hop producing `goal_out`. Change: when `goal_actions` is non-empty and
`action_met` is FALSE for the current path, do **not** append-and-`continue` — fall
through to neighbor expansion so the producer's edges (including the synthesized terminal
edge, §2.5) are followed. Append-as-candidate only when `artifact_met AND action_met`.
This is a localized predicate + control-flow edit, not a BFS rewrite (Codex: VERIFIED
feasible).

### 2.5 Planning-time terminal edge synthesis (no persisted-table change)
`plan_chain` builds `adjacency` from the persisted `CliEdge` table (search.py:84-87) —
Codex VERIFIED. To reach `send_mail` (which has zero persisted incoming edges), synthesize
adjacency entries **in-memory, at plan time**, before BFS: for each producer P whose
outputs intersect a hub type H, and each terminal T satisfying some `goal_action` (§2.2),
add `(P, T, H)` to `adjacency[P]` if `H ∈ P.outputs ∩ T.inputs`. Scoped strictly to
terminals matching a requested action — the general hub down-weight (edges.py:30) is
untouched for all other pairs, so the 192-text-CLI explosion does not reopen. `via_type`
is preserved (= H) for hop tracing. The persisted `CliEdge` table and `compute_edges` are
**not** modified.

### 2.6 Start-selection for pure-action goals (Codex VERIFIED gap; 3rd-pass narrowed)
A pure action with empty `goal_inputs` AND empty `goal_outputs` still cannot start at
`send_mail`: empty inputs select only no-input CLIs (search.py:97-100), but
`send_mail.input_types='text'`. Resolution: **only when `goal_outputs` is empty** (a pure
action with no artifact to produce first), the start set additionally includes any terminal
satisfying a requested action, regardless of its declared inputs.

**3rd-pass fix — gate on `not goal_out`, NOT merely `goal_actions` non-empty.** Codex found
that admitting action terminals as starts for a *compound* goal (non-empty `goal_outputs`)
is unsafe: with two matching terminals, terminal A's confirmation `text` output could be
consumed as the "artifact" feeding terminal B, falsely satisfying the compound predicate.
So for a compound goal the action terminal is reachable ONLY as a synthesized final hop
(§2.5) downstream of a real producer — never as a start. Pure-action (empty `goal_outputs`)
is the only case that admits an action terminal as a start.

### 2.7 Self-authorization — SLUG-scoped, final-position only (3rd-pass fix)
The adapter can't pre-resolve enums without duplicating the action map, so **the planner
owns resolution**: `plan_chain`/`plan_cli_chain` gain `goal_actions`; the adapter passes
`goal_actions` verbatim and does NOT pre-resolve enums.

**3rd-pass fix — do NOT union the terminal's enum into a class-wide `allow_side_effects`.**
Codex found that unioning e.g. `writes-fs` (a `file_write` terminal's enum) into
`allow_side_effects` would globally admit all 32 live inferred `writes-fs` CLIs as valid
mid-chain hops — a security regression. Instead, self-authorization is **slug-scoped and
final-position-only**:

- The planner computes `action_terminals: set[str]` = the exact slugs matched to a
  requested action (§2.2).
- `_hop_excluded` is consulted as today for every hop with the caller's (unmodified)
  `allow_side_effects`. The ONLY relaxation: a hop is additionally allowed if it is in
  `action_terminals` AND it is the FINAL hop of the path being evaluated. No other hop, and
  no other CLI of the same enum class, gains authorization.
- Mechanism: pass `action_terminals` + a `is_final` flag into the exclusion check at the
  terminal-evaluation site (search.py:110-116), rather than mutating the shared
  `allow_side_effects` set. `_hop_excluded`'s existing signature/logic is unchanged; the
  planner wraps it: `excluded = _hop_excluded(caps, allow) and not (is_final and slug in
  action_terminals)`.
- Explicit caller `allow_side_effects` remains class-wide (an operator opting into
  `writes-fs` accepts that blast radius knowingly) — only the *implicit action
  self-authorization* is slug-scoped.

### 2.8 Shared action-vocab contract — no cross-repo duplication (3rd-pass fix)
Codex flagged that the spec had the planner own `_ACTION_REQUIRES_TAG` while implying the
adapter must validate `goal_actions` against it and retry — with no mechanism, that forces
a duplicated map across two repos. Resolution: **the adapter does NOT own or duplicate the
map. Validation lives entirely in the registry.**

- The adapter's tag inference emits `goal_actions` and forwards them **verbatim** to
  `plan_cli_chain` (the existing MCP `_mcp_call` path). It performs no action-verb
  validation of its own.
- The registry's `plan_cli_chain` op validates each action verb against
  `_ACTION_REQUIRES_TAG` (the single owner). An unknown verb returns a **structured op
  error** (`{"error": "unknown action verb: <v>; known: [...]"}`) via the existing
  ops error channel (ops_registry already returns string errors, e.g. the unknown-key
  path at ops_registry.py:101).
- **4th-pass fix — the "reuse the existing retry loop" claim is FALSE; a new decode +
  reinference path is required (Codex REFUTED).** The 3rd-pass text claimed the adapter
  reuses `_infer_capability_tags`'s vocab-reject loop. It cannot, for two verified code
  reasons:
  1. **Wrong path, wrong vocabulary.** `_infer_capability_tags`'s only retry is at
     cli_registry.py:545-568 and fires on rejected **port tags**
     (`goal_inputs | goal_outputs - vocab`) — it runs at line 826, strictly BEFORE the
     planner is ever called (planner call ~line 899). It has no `goal_actions` awareness and
     no hook on the planner-error path. It is structurally the wrong loop.
  2. **The planner error is swallowed before the adapter can see the verb.** `_select_chain`
     (cli_registry.py:668) passes the planner response through `_unwrap_mcp_json` (line 684),
     which coerces a structured `{"error": ...}` object into a one-element list; `_select_chain`
     then finds no usable chain and raises a **generic** `"no usable plan"` / `"no healthy
     chain for goal"` (lines 686, 706), discarding the structured detail. The rejected verb
     and known-verbs list never reach any caller, let alone the model.
- **Required mechanism (explicit, new — not a reuse):**
  1. `_unwrap_mcp_json` (or a thin wrapper at the `plan_cli_chain` call site) must detect a
     structured `{"error": "unknown action verb: <v>; known: [...]"}` payload BEFORE
     `_select_chain` flattens it, and raise a typed `UnknownActionVerbError(verb, known)`
     rather than letting it degrade to the generic "no healthy chain". **6th-pass fix
     (type named in 7th pass):** any OTHER structured `{"error": ...}` payload from
     `plan_cli_chain` (e.g. the §2.2 `action verb integrity` ValueError) is raised as
     `PlannerStructuredError(message)` — a new typed, message-preserving adapter exception —
     with ZERO corrective reinference; only the unknown-verb shape triggers reinference.
     Neither shape may degrade to the generic "no healthy chain".
  2. A NEW one-shot reinference step at the planner call site catches
     `UnknownActionVerbError`, re-invokes tag inference with a corrective message naming the
     rejected verb and the `known` list from the payload (mirroring the *shape* of the
     545-568 corrective retry, but on the action-verb axis and on the planner-error path), and
     re-calls `plan_cli_chain` once. A second failure raises (no infinite loop).
  3. This may be factored as a small reusable "corrective reinference" helper that both the
     existing port-tag retry and the new action-verb retry call — but that refactor is
     optional; the load-bearing requirement is that the action-verb error is *decoded* and
     *drives one reinference*, which no current code path does.
- The registry side is unchanged from the 3rd-pass design: it owns `_ACTION_REQUIRES_TAG`,
  validates, and emits the structured error. The known-verbs list still travels in the error
  payload so the model gets the vocabulary without the adapter hardcoding it.
- Net: `_ACTION_REQUIRES_TAG` exists in exactly one place (the planner). The adapter learns
  the vocabulary at runtime from the registry's error payload — but via a NEW decode +
  reinference path, not the pre-existing port-tag loop. Contract test required: adapter
  decodes the structured verb error into `UnknownActionVerbError` and drives exactly one
  reinference (assert the corrective message names the rejected verb + known list).

---

## 3. Components & boundaries (all plumbing enumerated — Codex found 5 omissions)

| Unit | Responsibility | Change |
|---|---|---|
| `hermes_adapter/tools/cli_registry.py::_TAG_INFER_SYSTEM` | goal → 3 tag lists | Add `goal_actions` (intent-tag verbs); stop overloading `goal_outputs` for actions |
| `hermes_adapter/tools/cli_registry.py::_infer_capability_tags` | parse model JSON | Parse `goal_actions`; allow empty `goal_outputs` when `goal_actions` present. Does NOT validate action verbs against the map (§2.8 — registry owns validation). Its 545-568 retry stays port-tag-only; the action-verb reinference is a SEPARATE new path (see decode row below), NOT this loop |
| `hermes_adapter/tools/cli_registry.py::_unwrap_mcp_json` / `_select_chain` (573, 668) | flatten planner response | **4th-pass NEW (Codex REFUTED reuse):** detect a structured `{"error": "unknown action verb..."}` payload BEFORE flattening and raise typed `UnknownActionVerbError(verb, known)`; any other structured error payload (e.g. §2.2 integrity) raises `PlannerStructuredError(message)` with zero reinference — currently it coerces the error to a 1-elem list and `_select_chain` raises a generic "no healthy chain" (686/706), swallowing the verb |
| `hermes_adapter/tools/cli_registry.py` discovery (~843) | `output_term = goal_outputs[0]` | **Codex VERIFIED crash:** guard empty `goal_outputs`; when empty + `goal_actions` present, discover via the action term instead of `goal_outputs[0]`; restructure the logging/fallback/error branches that assume a non-empty output term |
| `hermes_adapter/tools/cli_registry.py` planner call (~899-903) | pass tags to planner | Forward `goal_actions`; STOP pre-resolving `allow_side_effects` from side_effects (planner owns resolution now). **4th-pass NEW:** catch `UnknownActionVerbError`, run ONE corrective reinference naming the rejected verb + `known` list, re-call `plan_cli_chain` once, then raise (§2.8) |
| `hermes_adapter/tools/cli_registry.py` tool schema (~387) | MCP tool input schema | **Codex VERIFIED omission:** add `goal_actions` to `plan_cli_chain` tool properties |
| `core/ops_registry.py` (~37, 101) | op input schema + unknown-key rejection | **Codex VERIFIED omission:** add `goal_actions` to the `plan_cli_chain` Op schema `properties`, else validation rejects it as an unknown key (ops_registry.py:101) |
| `core/planner/search.py::plan_chain` | chain enumeration | `goal_actions` param, `_ACTION_REQUIRES_TAG` (validate verbs, §2.8), tag-keyed matching with the max-one-verb-per-live-terminal invariant — multi-match is a hard error, no resolution logic; data-side retag is ordering step 0 (§2.2), tag-keyed terminal predicate (§2.3), short-circuit edit (§2.4), terminal edge synthesis (§2.5), action-terminal starts gated on empty `goal_outputs` (§2.6), slug-scoped final-position self-authorization (§2.7) |
| `core/catalog/queries.py::plan_cli_chain` | public wrapper | Thread `goal_actions` through; return structured error for unknown action verb (§2.8) |
| `core/planner/search.py::_hop_excluded` | hop prune | **Unchanged** signature/logic; the planner wraps its result with the slug-scoped final-position relaxation (§2.7) — it does NOT receive a widened allow-set |
| `core/graph/edges.py` | persisted edges | **Unchanged** (synthesis is planning-time only) |

---

## 4. Acceptance criteria (reconstituted)

> **DECAYED AND RESTORED 2026-09-09.** The §2.2 durability caveat came true: a
> `populate.py` delete+recreate feed run erased BOTH live data fixes below, and the
> two live-registry planner tests had been red ever since (carried across sessions as
> "9 pre-existing failures, unowned"). Re-verified against
> `~/.hermes/cli-registry.db` and re-applied, backup first, each with an exact
> affected-row-count == 1 assertion:
>
> | field | found | restored to | authority |
> |---|---|---|---|
> | `send_mail.intent_tags` | `notify,send` | `send` | §2.2 retag decision (this spec, line 33) |
> | `send_mail.output_types` | `''` (empty) | `text` | AC-01 / reachability-slice spec §2 |
>
> The premise behind the retag has WEAKENED but still holds: `send_mail` is no longer
> the sole carrier of a map tag — `irc` now carries `search,tail,send` — but `irc`
> matches only ONE verb (`email`), so `send_mail` remains the only multi-verb offender.
> If a second multi-verb terminal ever appears, §2.2's "generalizing from n=1" argument
> no longer applies and the decision must be revisited, not re-applied.
>
> Post-restore: `pytest tests/test_planner.py` 41 passed; `send_mail` sits at sorted
> position 19/100 (spec documented 18/100 — the registry has grown 475 -> 573 CLIs, and
> the test asserts presence within the cap, not an exact rank).
>
> **NOW DURABLE (same session).** `populate()` no longer overwrites a capability row
> marked `provenance='manual'`, and `send_mail`'s row carries that marker. The
> protection already existed for `tools/backfill_capabilities.py`, but `provenance` was
> added by `ensure_provenance_columns()` as a runtime `ALTER TABLE` and was never on the
> SQLModel `Capability` class — so `populate()`, which goes through the ORM, could not
> see the flag and erased hand-fixes regardless. The column is now a model field and the
> live DB has been migrated.
>
> Proven against a COPY of the live registry: a full 575-CLI feed re-run proposing the
> original `notify,send` / `output_types=''` values left the row untouched. Negative
> control: with `provenance` cleared to NULL the same run decays it exactly as before,
> so the marker is what protects it. Unit-pinned by
> `test_manual_provenance_capability_survives_a_feed_rerun` and its counterpart
> `test_non_manual_capability_is_still_refreshed_by_the_feed` — the second matters as
> much as the first, since "preserve manual" is one `if` away from "never update
> anything", which would silently freeze the registry.
>
> **Operator note:** a hand-fix is only durable if you MARK it. Set
> `provenance='manual'` on the row in the same transaction as the fix, or the next feed
> run still eats it.

- **AC-01** — DONE (`3a78aa8`): declared-`external` recognition + `send_mail.output_types`
  live backfill. Documents the enum-recognition mechanism. No further work.
- **AC-02** — Verification test: `send_mail` reachable at the DEFAULT cap. Codex flagged a
  tiny fixture insufficient — use either the exact live-row probe OR a fixture with 100+
  competing candidates, asserting presence at `max_candidate_chains=100`.
- **AC-03** — Backfill `seed_anthropic_index` in the live DB (backup first, atomic UPDATE):
  `side_effect='writes-fs'`, `input_types='path'`, `output_types=''`, `confidence='inferred'`.
  (Codex: `path` is real vocab per capability_repair.py:27; `declared` is NOT grounded —
  keep `inferred`.) Verify: exact affected-row count == 1, re-read matches, and
  `_hop_excluded(row, set())` == True (writes-fs excluded by default) / == False when
  `allow_side_effects={'writes-fs'}`.
- **AC-04** — Reproduce FIRST: a handler test showing a compound goal string handed to
  `run_cli_command` gets its producer sub-goal swallowed by the `len(healthy)==1` bypass
  (cli_registry.py:893). Then the guard: bypass defers to the planner when `goal_actions`
  is non-empty AND a produce artifact (`goal_outputs`) is also present. Assert the exact
  planner arguments (`goal_actions` forwarded) AND the exact selected chain (producer
  retained), not merely that the bypass didn't fire (Codex UNCERTAIN otherwise). RED-first.
- **AC-05** — Live E2E, single attempt, `--max-time 600`. A real producer→`send_mail`
  2-hop chain plans and executes. Codex-hardened proof of handoff: because every hop is
  injected with the ORIGINAL goal (cli_registry.py:944) independent of prior stdout, the
  unique token MUST be one **generated by hop 1 at runtime and absent from the goal
  string** — its appearance in the received mail body is the only proof hop-1 output
  actually reached hop-2. Assert exact ordered selected slugs via explicit instrumentation
  (the success response returns stdout/exit code, not the chain — cli_registry.py:964 — so
  the plan step must log or return the selected slug order for the test to observe). No
  blind re-send on exit-124.

---

## 5. Testing strategy

- **AC-02**: pure unit; 100+-contention fixture OR live-row probe. Deterministic.
- **AC-03**: no unit test (data fix). Verification = row-count + re-read + `_hop_excluded`
  assertions. Backup is rollback.
- **`goal_actions` planner logic**: RED-first unit tests in `tests/test_planner.py`:
  (a) compound goal (`goal_outputs=['text'], goal_actions=['email']`) plans a 2-hop
  producer→send_mail chain, producer strictly before send_mail;
  (b) a plain producer does NOT short-circuit when `goal_actions` is set;
  (c) `goal_actions=[]` produces byte-identical output to today (regression guard);
  (d) the terminal-edge synthesis does NOT create chains into non-requested side-effect
      terminals (e.g. a `network` terminal when only `email` was requested);
  (e) a dual-capable CLI (produces goal_out AND has the action tag) does NOT satisfy a
      compound goal in ONE hop (artifact must precede action, §2.3);
  (f) an unknown action verb (not in `_ACTION_REQUIRES_TAG`) returns a structured error, not
      silently dropped (§2.8);
  (g) pure-action goal (empty goal_outputs, non-empty goal_actions) starts at and returns
      the action terminal (§2.6);
  (h) **max-one-verb-per-live-terminal (§2.2 invariant, 4th-pass — RED-first).** Assert that
      for EVERY live terminal, at most one verb in `_ACTION_REQUIRES_TAG` matches its actual
      `intent_tags`. This test MUST reproduce the current `send_mail` double-match
      (`notify,send` → both `email` and `notify`) as RED, then pass once the §2.2 retag
      lands. A pairwise-disjoint-map-values check is NECESSARY but explicitly NOT
      sufficient — the test asserts over live tags, not the map. Live-DB assertions are
      skipif-guarded (AC-02 probe pattern); a hermetic fixture twin asserts the
      multi-match-is-hard-error path on a synthetic double-tagged terminal;
  (i) a compound goal does NOT admit an action terminal as a START (§2.6 gate) — only as a
      synthesized final hop after a producer;
  (j) slug-scoped final-position auth (§2.7): a `writes-fs` action terminal being the final
      hop does NOT admit other `writes-fs` CLIs as mid-chain hops (they stay excluded);
  (k) **post-retag routing (§2.2).** With `send_mail` retagged to `send`, an `email` goal
      routes to it and a `notify` goal does NOT (it matches zero live terminals and plans
      no chain — asserted as no-chain, not as a mis-route to mail).
- **Adapter decode + reinference (§2.8, 4th-pass — hermes-adapter)**: RED-first —
  (l) a `plan_cli_chain` response carrying `{"error": "unknown action verb: <v>; known:[...]"}`
      is decoded into `UnknownActionVerbError(verb, known)` BEFORE `_select_chain` flattens it
      (currently it degrades to a generic "no healthy chain" — assert that is now typed);
  (m) catching `UnknownActionVerbError` drives EXACTLY ONE corrective reinference whose
      message names the rejected verb + the `known` list, then re-calls `plan_cli_chain` once;
      a second failure raises (no loop);
  (n) **multi-match integrity error contract (§2.2, 6th-pass).** Registry side: on a
      synthetic double-tagged terminal, `plan_cli_chain` raises
      `ValueError("action verb integrity: ...")` naming the slug and both verbs, and each
      transport structures it (`_error_block` / `{"error": ...}` — mcp/server.py:38,
      a2a.py:22). Adapter side: that payload raises exactly `PlannerStructuredError` with
      the message preserved verbatim, and ZERO reinference calls (assert the exact exception
      type, the preserved message, and that the inference mock is not re-invoked).
- **AC-04**: RED-first handler test in hermes-adapter reproducing the swallow, then the
  guard; assert forwarded `goal_actions` + retained producer.
- **AC-05**: live, single attempt, runtime-token-in-mail-body assertion.

## 6. Error handling
- Tag inference emitting an out-of-map action verb: the REGISTRY validates and returns the
  structured `{"error": "unknown action verb..."}`; the ADAPTER decodes it into
  `UnknownActionVerbError` and drives one corrective reinference on the planner-error path
  (§2.8, 4th-pass). This is NOT the pre-existing `_infer_capability_tags` port-tag loop
  (which runs pre-planner and only handles `goal_inputs`/`goal_outputs`) — it is a new,
  separate decode+reinference path. One reinference then raise.
- Empty `goal_outputs` AND empty `goal_actions` → hard-fail (no goal at all), as today.
- Empty `goal_outputs` WITH non-empty `goal_actions` → valid pure-action goal; discovery
  uses the action term (§3 discovery row).
- Mid-chain hop failure → existing abort-with-partial_output (already shipped `7bd49d5`).

## 7. Scope boundaries (YAGNI)
Explicitly OUT:
- No change to the persisted edge table or `compute_edges` (synthesis is query-scoped).
- No priority-queue/best-first planner rewrite.
- No `max_candidate_chains` default change.
- No real Python I/O *inference* (the systemic `infer.py` gap that returns empty I/O for
  every Python CLI) — separate ticket; here we backfill the one row and fix planner semantics.
- **Multi-action-per-goal is OUT** (Codex REFUTED the first draft's "N actions on one
  terminal is fine"): one final action hop satisfying ONE action verb. A goal with two
  distinct actions ("email me AND post a webhook") is not supported this ticket — it needs
  multiple terminal hops, a separate design. `goal_actions` accepts a list for forward
  compatibility, but the planner asserts len ≤ 1 and errors otherwise (explicit, not silent).

## 8. Ordering (Codex-corrected — atomic cross-repo deploy)
Registry-side schema must deploy BEFORE the adapter forwards the new key, or
`goal_actions` is rejected as an unknown input key (ops_registry.py:101):
0. **Data prerequisite — the §2.2 retag:** backfill `send_mail.intent_tags`
   `'notify,send'` → `'send'` in the LIVE `~/.hermes/cli-registry.db` (backup first,
   row-count-asserted UPDATE, re-read verify — AC-03 runbook). Lands with the RED-first
   invariant test (h): RED against the current row, GREEN after the UPDATE.
1. **Registry first:** `plan_chain` semantics + `core/ops_registry.py` schema + wrapper.
   Land + test in isolation (planner unit tests a–k green).
2. **Adapter atomically:** tag inference + empty-output discovery restructure + tool
   schema + planner call + bypass guard — all together (partial deploy = unknown-key
   rejection or discovery crash).
3. AC-05 live E2E last.
(The former "AC-02/AC-03 can land first" note is satisfied: both shipped 2026-07-12 via the
split slice, a2a `e9df044`.)
