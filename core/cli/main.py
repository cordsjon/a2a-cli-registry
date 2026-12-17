# core/cli/main.py
import argparse
import json
import os
import subprocess
import sys
import time

try:
    import tomllib as _toml          # py3.11+
except ModuleNotFoundError:          # pragma: no cover
    import tomli as _toml

from core.store.db import init_db, get_session, with_file_lock
from core.prober.prober import probe_fleet, probe_slugs
from core.models import Cli
from core.prober.smoke import smoke_rows
from core.catalog import queries
from core.discovery.cli_audit_source import CliAuditSource
from core.adapters.python_adapter import PythonAdapter
from core.adapters.stub_adapter import StubAdapter
from core.vocabulary import VocabularyRegistry
from core.populate import populate
from core.autodiscover.audit import DEFAULT_AUDIT_LOG

#: The registry the live service actually serves. `cli-registry-serve.sh`
#: launches `serve` with an explicit `--db $HOME/.hermes/cli-registry.db`, so
#: this is the DB behind :9113 -- and the one every ad-hoc command must reach
#: by default too.
#:
#: This used to default to the bare relative "registry.db", which resolved
#: against the caller's cwd. In the repo that is a stale copy (479 rows, last
#: written 2026-08-03, vs 572 live): reads answered from dead data and writes
#: landed where nothing serves, with no error either way. Anywhere else it
#: silently CREATED an empty DB. `tools/reclassify_*.py` already used the
#: pattern below; these entrypoints never got migrated.
DEFAULT_DB = os.path.join(os.path.expanduser("~"), ".hermes", "cli-registry.db")

#: Honored by cli-registry-serve.sh; same name here so one override moves both.
DB_ENV_VAR = "REGISTRY_DB"

#: Default for --audit-log, taken from the package that owns the format so the
#: flag's default and the writer's path cannot drift apart.
AUTODISCOVER_AUDIT_LOG = DEFAULT_AUDIT_LOG


def resolve_db(db: str | None) -> str:
    """Resolve the DB path: explicit flag > $REGISTRY_DB > DEFAULT_DB.

    `~` and `$VARS` are expanded so an operator-supplied path never reaches
    sqlite as a literal that would be created as a weird relative file.
    """
    chosen = db or os.environ.get(DB_ENV_VAR) or DEFAULT_DB
    return os.path.expanduser(os.path.expandvars(chosen))


def _adapters():
    """The language adapters every mutating command dispatches through.

    PythonAdapter infers from --help; StubAdapter supplies declared-only
    health_cmd for go/node/shell. Both populate AND probe must use the same
    set so a CLI that populate accepts is also one probe can health-check —
    otherwise non-Python CLIs silently stay 'unknown' after a probe sweep.
    """
    return [PythonAdapter(), StubAdapter()]


def _db_lock_path(db_path: str) -> str:
    """Sidecar lock file serializing mutating commands on one registry DB.

    A separate <db>.lock file (not the DB file itself) keeps the advisory lock
    independent of SQLite's own file handling, and lets the lock be held BEFORE
    init_db so two first-run commands cannot race schema creation, and a probe
    sweep cannot interleave with a populate's delete/insert.
    """
    return db_path + ".lock"


def load_config(path: str) -> dict:
    with open(path, "rb") as fh:
        return _toml.load(fh)


class _RealClock:
    def now(self) -> float:
        return time.time()


def _build_source_and_vocab(config_path: str):
    cfg = load_config(config_path)
    src = CliAuditSource(cfg["cli_audit_path"])
    vocab_cfg = cfg.get("vocabulary", {})
    vocab = VocabularyRegistry(
        registered=set(vocab_cfg.get("registered", [])),
        aliases=vocab_cfg.get("aliases", {}),
    )
    return cfg, src, vocab


# populate()'s own default; mirrored here so an absent config key behaves
# identically to calling populate() with no threshold override.
_DEFAULT_MASS_REMOVAL = 0.30


def _mass_removal_threshold(cfg: dict) -> float:
    """Read the populate mass-removal guard from config, falling back to
    populate()'s own default when [thresholds].mass_removal is absent.

    Keeps config optional: a config without a [thresholds] section still works.
    """
    return cfg.get("thresholds", {}).get("mass_removal", _DEFAULT_MASS_REMOVAL)


def _populate_options(cfg: dict) -> dict:
    """Keyword arguments populate() takes from config. Absent keys are omitted,
    so callers stubbing populate() with the old signature keep working."""
    if cfg.get("populate", {}).get("drop_missing_paths"):
        return {"drop_missing_paths": True}
    return {}


_PROBE_DEFAULTS = {"probe_timeout": 10.0, "max_probe_output_bytes": 65536,
                   "probe_concurrency": 8, "staleness_ttl": 3600}


def _probe_config(cfg: dict) -> dict:
    """Read the [probe] table, falling back to code defaults per key."""
    p = cfg.get("probe", {})
    return {k: p.get(k, d) for k, d in _PROBE_DEFAULTS.items()}


#: Commands whose flags must be spelled exactly. argparse accepts any
#: unambiguous prefix by default, so `--retry-lock` silently satisfies
#: `--retry-locked` -- and would keep doing so until a later `--retry-lockout`
#: made it ambiguous and broke a detached hook run at 3am. These two commands
#: are started by a hook and by a schedule, where a typo has no reader.
_EXACT_FLAG_COMMANDS = ("autodiscover", "proposals")


def _first_positional(argv) -> str | None:
    for token in argv:
        if not token.startswith("-"):
            return token
    return None


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(
        prog="a2a-cli-registry",
        # Abbreviation matching stays on for every pre-existing command: it is
        # a published convenience there, and turning it off globally would
        # break callers [TENET: do-no-harm].
        allow_abbrev=_first_positional(argv) not in _EXACT_FLAG_COMMANDS,
    )
    parser.add_argument(
        "command",
        choices=["audit", "discover", "populate", "lifecycle", "serve",
                 "graph", "probe", "overview", "okf-produce", "okf-ingest",
                 "remediate", "ard-resolve", "autodiscover", "proposals"],
    )
    parser.add_argument(
        "--db", default=None,
        help=(f"registry DB (default: ${DB_ENV_VAR} or {DEFAULT_DB}); "
              "the DB the live service on :9113 serves"),
    )
    parser.add_argument("--config", default="examples/reference-fleet/config.toml")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--slug", action="append", default=[],
                        help="[probe] probe only this row; repeatable. Exits 1 if "
                             "a named row is absent or disabled")
    parser.add_argument("--smoke", action="store_true",
                        help="[probe] run launch_spec.smoke and write work_status, "
                             "not health_status")
    parser.add_argument("--allow-network", action="store_true",
                        help="[probe --smoke] also run smokes not declared "
                             "side_effects none or tmp")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--strict-port", action="store_true",
        help="[serve] fail if --port is in use instead of auto-selecting the "
             "next free port",
    )
    parser.add_argument("--query", default="")
    parser.add_argument("--out", default="./bundle",
                        help="[okf-produce] output directory for the bundle")
    parser.add_argument("--bundle", default="./bundle",
                        help="[okf-ingest] input bundle directory to read from")
    parser.add_argument("--file", action="store_true",
                        help="[remediate] actually file Paperclip issues (default: dry-run)")
    parser.add_argument("--apply-safe", action="store_true",
                        help="[remediate] arm SafeFixer: wheel-only install + isolated re-probe into demo/ venv")
    parser.add_argument("--max-llm-calls", type=int, default=0,
                        help="[remediate] Hermes diagnosis batch cap (default 0 = skip Hermes)")
    parser.add_argument("--base-url", default="",
                        help="[ard-resolve] registry base URL to resolve against")
    parser.add_argument("--type", dest="ard_type", choices=["mcp", "a2a"], default="mcp",
                        help="[ard-resolve] artifact type to resolve")
    parser.add_argument("--emit", choices=["claude", "openworker", "hermes"], default="",
                        help="[ard-resolve] emit a consumer config snippet (mcp only)")
    parser.add_argument("--check", action="store_true",
                        help="[ard-resolve] self-check: verify own catalog entries are live")
    parser.add_argument("--now", action="store_true",
                        help="[autodiscover] run the scan now (required; there is no implicit run)")
    parser.add_argument("--project", default=None,
                        help="[autodiscover] scan only this project from the project registry")
    parser.add_argument("--trigger", choices=["manual", "post-commit"], default="manual",
                        help="[autodiscover] what started this run (default: manual). "
                             "'scheduled' is not accepted here; only --scheduled sets it")
    parser.add_argument("--scheduled", action="store_true",
                        help="[autodiscover] records trigger 'scheduled'; set only by the schedule")
    parser.add_argument("--retry-locked", type=int, default=0,
                        help="[autodiscover] retry a held registry lock this many extra times, "
                             "30s apart (default: 0)")
    parser.add_argument("--allow-mass-retire", action="store_true",
                        help="[autodiscover] override the mass-retire breaker for this run")
    parser.add_argument("--audit-log", default=AUTODISCOVER_AUDIT_LOG,
                        help=f"[autodiscover/proposals] run + review log (default: {AUTODISCOVER_AUDIT_LOG})")
    parser.add_argument("--list", action="store_true",
                        help="[proposals] list proposals, starvation header first")
    parser.add_argument("--approve", default=None, metavar="CLI_IDENTITY",
                        help="[proposals] approve a proposed entry: the only path that writes a cli row")
    parser.add_argument("--reject", default=None, metavar="CLI_IDENTITY",
                        help="[proposals] reject a proposed entry")
    parser.add_argument("--unreject", default=None, metavar="CLI_IDENTITY",
                        help="[proposals] return a rejected entry to proposed")
    parser.add_argument("--revoke", default=None, metavar="CLI_IDENTITY",
                        help="[proposals] revoke an active entry: undo a bad approval")
    args, _rest = parser.parse_known_args(argv)
    # `parse_known_args` drops an unknown flag silently, so a renamed or
    # misspelled one becomes a no-op. For these two commands that is a hook
    # firing with an argument the parser never saw -- refuse instead, before
    # the lock, before the DB and with no audit record.
    if args.command in ("autodiscover", "proposals") and _rest:
        print(f"{args.command}: unknown argument: {_rest[0]}", file=sys.stderr)
        return 2
    # Normalize once, at the single seam: every `args.db` use below (12 of
    # them) then gets an absolute, expanded path without each call site having
    # to remember to resolve it.
    args.db = resolve_db(args.db)

    if args.command == "discover":
        # A pure --dry-run discover only LISTS; it must not create registry.db.
        # Defer init_db until we actually write.
        _cfg, src, vocab = _build_source_and_vocab(args.config)
        records = src.discover()
        for r in records:
            print(r.slug)
        if not args.dry_run:
            with with_file_lock(_db_lock_path(args.db)):
                engine = init_db(args.db)
                with get_session(engine) as session:
                    populate(session, src, _adapters(), vocab, _RealClock(),
                             mass_removal_threshold=_mass_removal_threshold(_cfg),
                             **_populate_options(_cfg))
        return 0

    if args.command == "autodiscover":
        # Dispatched above every init_db call: the scan must not open the DB
        # before it holds the lock, and a refused input must not create a DB
        # file at all.
        from core.autodiscover.config import ConfigError
        from core.autodiscover import run as autodiscover_run
        if not args.now:
            print("autodiscover: --now is required", file=sys.stderr)
            return 2
        if args.scheduled:
            args.trigger = "scheduled"
        try:
            return autodiscover_run.run_from_args(args)
        except ConfigError as exc:
            # One operator line, exit 2, no audit record: a run whose config
            # never loaded never started.
            print(f"autodiscover: {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"autodiscover: {exc}", file=sys.stderr)
            return 2

    if args.command == "proposals":
        from core.autodiscover import audit as ad_audit
        from core.autodiscover import proposals as ad_proposals
        verbs = [("list", args.list), ("approve", args.approve),
                 ("reject", args.reject), ("unreject", args.unreject),
                 ("revoke", args.revoke)]
        chosen = [(name, value) for name, value in verbs if value]
        if len(chosen) != 1:
            print("proposals: give exactly one of --list/--approve/--reject/"
                  "--unreject/--revoke", file=sys.stderr)
            return 2
        verb, target = chosen[0]
        if len(args.slug) > 1:
            print("proposals: --slug may be given at most once", file=sys.stderr)
            return 2
        audit_log = os.path.expanduser(args.audit_log)
        # init_db inside the lock, like okf-ingest: two first-run commands
        # must not race schema creation.
        with with_file_lock(_db_lock_path(args.db)):
            engine = init_db(args.db)
            with get_session(engine) as session:
                if verb == "list":
                    print(ad_proposals.list_proposals(session, audit_log))
                    return 0
                now = _RealClock().now()
                try:
                    if verb == "approve":
                        fields = ad_proposals.approve(
                            session, target, args.slug[0] if args.slug else None, now)
                        note = None
                    elif verb == "reject":
                        fields = ad_proposals.reject(session, target, now)
                        note = None
                    elif verb == "unreject":
                        fields = ad_proposals.unreject(session, target, now)
                        note = None
                    else:
                        fields, note = ad_proposals.revoke(session, target, now)
                except ad_proposals.ReviewRefused as exc:
                    print(f"proposals: {exc}", file=sys.stderr)
                    return 1
        # Appended AFTER the commit returned, never before: a record for a
        # transaction that then rolled back would be a lie.
        ad_audit.append_record(audit_log, ad_audit.review_record(**fields))
        if note:
            print(f"proposals: {note}")
        print(f"proposals: {fields['action']} {fields['cli_identity']} "
              f"-> {fields['to_state']}")
        return 0

    if args.command == "ard-resolve":
        # Pure network/stdout command: it must reach neither init_db nor the
        # sidecar lock, so it dispatches here — above every DB-touching branch.
        # `resolve` is looked up on the MODULE at call time (not imported by
        # name) so tests can monkeypatch core.ard.resolve.resolve.
        import core.ard.resolve as ard_resolve
        from core.ard.emit import emit as ard_emit
        if args.check:
            from core.ard.check import run_check     # Task 8
            return run_check(args.base_url or
                             os.environ.get("A2A_BASE_URL", "http://localhost:8080"))
        if not args.base_url:
            print("ard-resolve: --base-url is required", file=sys.stderr)
            return 2
        if args.emit and args.ard_type != "mcp":
            # AC-2.4: reject the nonsense combo BEFORE any network I/O.
            print("ard-resolve: --emit is only valid with --type mcp", file=sys.stderr)
            return 2
        try:
            resolved = ard_resolve.resolve(args.base_url, args.ard_type)
        except ard_resolve.ArdError as e:
            # One operator-facing line, no traceback: ArdError messages are
            # already safe to print as-is.
            print(f"ard-resolve: {e}", file=sys.stderr)
            return 1
        print(ard_emit(args.emit, resolved) if args.emit else resolved)
        return 0

    if args.command in ("audit", "lifecycle"):
        # Still pending — fail loudly BEFORE init_db so we never leave an empty
        # registry.db behind for a command that did nothing.
        print(f"{args.command}: not implemented in v1.0 (tracked for a follow-up)",
              file=sys.stderr)
        return 2

    if args.command == "okf-produce":
        # Read-only export: no lock needed, creates its own engine.
        from core.okf import produce_bundle
        engine = init_db(args.db)
        with get_session(engine) as session:
            result = produce_bundle(session, args.out)
        print(f"okf-produce: wrote {result['concepts']} concept(s) to {args.out}",
              file=sys.stderr)
        return 0

    if args.command == "okf-ingest":
        # Mutating: acquire the sidecar lock BEFORE init_db so schema creation
        # cannot race a concurrent first-run command (mirrors discover/populate).
        from core.okf import ingest_bundle
        with with_file_lock(_db_lock_path(args.db)):
            engine = init_db(args.db)
            with get_session(engine) as session:
                result = ingest_bundle(session, args.bundle)
        print(f"okf-ingest: updated {result['updated']}, skipped {result['skipped']}, "
              f"failed {result['failed']}", file=sys.stderr)
        return 1 if result["failed"] else 0

    if args.command == "remediate":
        import uuid
        from core.remediation.run import run_remediate
        from core.remediation.hermes_adapter import HermesAdapter
        # remediate-specific --out default: --out still defaults to ./bundle
        # (okf-produce's default), so substitute ./proposals.json when unset.
        out_path = "./proposals.json" if args.out == "./bundle" else args.out
        # DB-read failure -> exit 2 BEFORE writing any proposals.json (spec §6).
        try:
            engine = init_db(args.db)
            with get_session(engine) as session:
                from core.remediation.run import read_unhealthy
                read_unhealthy(session)  # force a read; surfaces a corrupt/unreadable DB
        except Exception as exc:   # narrow: DB open/read is the only thing here
            print(f"remediate: cannot read DB: {exc}", file=sys.stderr)
            return 2
        sid = str(uuid.uuid4())
        generated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        hermes = HermesAdapter() if args.max_llm_calls > 0 else None
        # SafeFixer is ARMED: when --apply-safe is set it runs real wheel-only
        # installs into an isolated demo/ venv and re-probes (spec §3.4).
        safe_fixer = None
        if args.apply_safe:
            from core.remediation.safe_fixer import SafeFixer
            safe_fixer = SafeFixer(demo_dir="demo")
        # The armed path MUTATES the DB (the health_status/fixed_by flip + the
        # ALTER migration). Hold the same sidecar file-lock every other write
        # command uses (discover/produce/populate/probe) so a concurrent probe
        # can't clobber the flip and two armed runs can't race the ALTER. The
        # read-only default (no --apply-safe) never writes the DB, so it stays
        # lock-free.
        from contextlib import nullcontext
        write_lock = (with_file_lock(_db_lock_path(args.db))
                      if args.apply_safe else nullcontext())
        summary = None
        try:
            with write_lock:
                # Close the create_all column gap inside the lock: an existing DB
                # predates Cli.fixed_by, which create_all never adds to an
                # already-existing table (the armed SafeFixer writes fixed_by).
                from core.store.migrations import ensure_fixed_by_column
                ensure_fixed_by_column(args.db)
                with get_session(engine) as session:
                    summary = run_remediate(
                        session, out_path=out_path, do_file=args.file,
                        apply_safe=args.apply_safe, max_llm_calls=args.max_llm_calls,
                        session_id=sid, generated_at=generated_at, hermes=hermes,
                        safe_fixer=safe_fixer, adapters=_adapters())
        except OSError as exc:
            # proposals.json write failure (disk/permission): summary lost, but
            # surface clearly and exit 4 (spec §6).
            print(f"remediate: failed to write proposals: {exc}", file=sys.stderr)
            return 4
        except (subprocess.CalledProcessError, json.JSONDecodeError) as exc:
            # paperclip.sh failed during --file filing. proposals.json was already
            # written (write happens before filing), so the deterministic findings
            # survive; report and exit 0.
            print(f"remediate: warning: Paperclip filing error: {exc}", file=sys.stderr)
            print(f"remediate: wrote {out_path}; issues_filed=0 (filing failed)",
                  file=sys.stderr)
            return 0
        print(json.dumps(summary["counts"]))
        print(f"remediate: wrote {out_path}; issues_filed={summary['issues_filed']}",
              file=sys.stderr)
        if summary["apply_safe_requested"]:
            print(f"remediate: --apply-safe applied {summary['fixes_applied']} fix(es)",
                  file=sys.stderr)
        return 0

    engine = init_db(args.db)

    if args.command == "serve":
        import uvicorn
        from core.server.app import create_app
        from core.server.portmanager import resolve_port, NoFreePortError
        from core.store.db import session_factory
        # Resolve the bind port BEFORE deriving A2A_BASE_URL: on a busy box the
        # requested port is often taken (e.g. dagu on 8080), so unless
        # --strict-port is set we auto-select the next free port. Everything
        # downstream (base_url, agent card, MCP allowed-hosts) must reference the
        # port we ACTUALLY bind, not the one originally requested.
        try:
            bind_port = resolve_port(args.host, args.port, strict=args.strict_port)
        except NoFreePortError as exc:
            print(f"serve: {exc}", file=sys.stderr)
            return 2
        if bind_port != args.port:
            print(f"serve: port {args.port} in use; bound {bind_port} instead",
                  file=sys.stderr)
        # Make the running server internally consistent with --host/bind_port.
        # Precedence: an explicit A2A_BASE_URL (e.g. a public URL behind a proxy)
        # always wins; otherwise derive it from --host/bind_port so BOTH the agent
        # card (core/server/app.py) AND the MCP allowed-hosts (core/mcp/http.py,
        # read at create_app time) point at the address we actually bind.
        # "0.0.0.0" is a bind-all address, not a reachable client address, so the
        # derived base_url substitutes localhost for it.
        if "A2A_BASE_URL" not in os.environ:
            reachable_host = "localhost" if args.host == "0.0.0.0" else args.host
            os.environ["A2A_BASE_URL"] = f"http://{reachable_host}:{bind_port}"
        # Per-request REST sessions + a build-time MCP session, both managed by
        # the app from this factory. The engine outlives the call via init_db.
        app = create_app(session_factory(engine))
        uvicorn.run(app, host=args.host, port=bind_port)
        return 0

    if args.command == "populate":
        _cfg, src, vocab = _build_source_and_vocab(args.config)
        # US-CLIREG-POPULATE-DELETE-GUARD-01 AC-01: --dry-run prints the plan
        # (would-be removals grouped by source_class, protected rows, breaker)
        # and writes nothing. Exit 3 when anything would be removed so a seed
        # apply.sh can gate its real populate on it. Only passed when set, so
        # callers stubbing populate() with the old signature keep working.
        extra = {"dry_run": True} if args.dry_run else {}
        extra.update(_populate_options(_cfg))
        with with_file_lock(_db_lock_path(args.db)):
            with get_session(engine) as session:
                result = populate(session, src, _adapters(), vocab, _RealClock(),
                                  mass_removal_threshold=_mass_removal_threshold(_cfg),
                                  **extra)
                if args.dry_run:
                    print(json.dumps(result, indent=2))
                    return 3 if result["would_remove"] else 0
                edges = len(queries.cli_graph(session))
        print(json.dumps({
            "added": result["added"],
            "removed": result["removed"],
            "protected": result.get("protected", {}),
            "dropped_missing_path": result.get("dropped_missing_path", []),
            "edges": edges,
        }))
        return 0

    if args.command == "probe":
        cfg = load_config(args.config)
        pc = _probe_config(cfg)
        # Same sidecar lock as populate: serialize the sweep against a
        # concurrent populate's delete/insert so probe never commits stale rows.
        with with_file_lock(_db_lock_path(args.db)):
            with get_session(engine) as session:
                options = dict(
                    concurrency=pc["probe_concurrency"],
                    probe_timeout=pc["probe_timeout"],
                    max_output_bytes=pc["max_probe_output_bytes"],
                    staleness_ttl=pc["staleness_ttl"],
                    dry_run=args.dry_run,
                )
                if args.smoke:
                    summary = smoke_rows(session, _RealClock(), slugs=args.slug,
                                         allow_network=args.allow_network, dry_run=args.dry_run)
                elif args.slug:
                    summary = probe_slugs(session, _adapters(), _RealClock(), args.slug, **options)
                else:
                    summary = probe_fleet(session, _adapters(), _RealClock(), **options)
        print(json.dumps(summary))
        return 1 if summary.get("not_probed") or summary.get("fail_slugs") else 0

    if args.command == "overview":
        from core.tui.overview import render_overview
        with get_session(engine) as session:
            rows = queries.search_clis(session, args.query)
            for r in rows:
                desc = queries.describe_cli(session, r["slug"])
                r["capabilities"] = desc["capabilities"] if desc else []
                # Here, not in search_clis: that row shape is a pinned API.
                r["work_status"] = session.get(Cli, r["slug"]).work_status
            graph = queries.cli_graph(session)
        # When --query filters the CLI set, restrict edges to those between
        # shown CLIs — otherwise the edge table references slugs absent from
        # the CLI table above. No query -> all rows shown -> all edges shown.
        shown = {r["slug"] for r in rows}
        graph = [e for e in graph if e["from"] in shown and e["to"] in shown]
        render_overview(rows, graph)
        return 0

    with get_session(engine) as session:
        # Only `graph` reaches here (audit/lifecycle short-circuited above).
        print(json.dumps(queries.cli_graph(session)))
        return 0


if __name__ == "__main__":          # `python -m core.cli.main ...`
    # Propagate the command's exit code (remediate returns 2/3/4) so a shell
    # caller sees it, matching the console-script entry (core.cli.main:main).
    sys.exit(main())
