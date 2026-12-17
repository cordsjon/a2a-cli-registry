from typing import Optional
from sqlmodel import SQLModel, Field


class Cli(SQLModel, table=True):
    slug: str = Field(primary_key=True)            # opaque stable id
    lang: str                                       # adapter id: python/go/node/shell
    bucket: Optional[str] = None
    project: Optional[str] = None
    path: Optional[str] = None                      # data, not identity
    launch_spec: str = "{}"                         # JSON: {kind, entrypoint, args_schema}
    description: str = ""
    # Independent of Capability.provenance; NULL means discovery-owned.
    description_provenance: Optional[str] = None
    source_class: Optional[str] = None              # opaque, except populate()'s removal guard (FEED_OWNED_SOURCE_CLASSES)
    health_cmd: Optional[str] = None
    health_status: str = "unknown"                   # healthy/unhealthy/unknown/stale/not_standalone
    health_checked_at: Optional[float] = None
    # launch_spec.smoke result: pass/fail/unknown. health_status only says it launches.
    # server_default matches the migration (store/migrations.py), so a fresh DB accepts the
    # raw INSERTs that omit the column, as an upgraded one does.
    work_status: str = Field(default="unknown", sa_column_kwargs={"server_default": "unknown"})
    work_checked_at: Optional[float] = None
    not_standalone: bool = False                    # US-CLIAUDIT-83: known not-a-standalone-CLI (sub-app or no-parser batch); never probed
    fixed_by: Optional[str] = None                   # 'remediation' if auto-fixed; else None
    enabled: bool = True
    a2a_invokable: bool = False                     # reserved, unread in v1
    source_run_id: Optional[str] = None
    last_seen_at: Optional[float] = None
    updated_at: Optional[float] = None


class Capability(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    cli_slug: str = Field(foreign_key="cli.slug")
    intent_tags: str = ""                           # CSV controlled-vocab verbs
    input_types: str = ""                           # CSV registered typed ports
    output_types: str = ""                          # CSV registered typed ports
    side_effect: str = "unknown"                    # none/writes-fs/network/external/destructive/unknown
    confidence: str = "declared"                    # declared/inferred
    # Discovery preserves manual/static/llm capabilities. Regeneration may
    # refresh static/llm values, but never manual values.
    provenance: Optional[str] = None


class CliEdge(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    from_slug: str = Field(foreign_key="cli.slug")
    to_slug: str = Field(foreign_key="cli.slug")
    via_type: str
    recomputed_at: float = 0.0


class Subscriber(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    url: str
    hmac_secret: str
    seq: int = 0
    enabled: bool = True


class Delivery(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    subscriber_id: int = Field(foreign_key="subscriber.id")
    event_id: str
    event_type: str
    payload: str
    attempts: int = 0
    delivered: bool = False
    dead_lettered: bool = False


class CliProposal(SQLModel, table=True):
    """A detected-but-unapproved CLI. The ONLY lifecycle authority for an
    autodiscovered CLI; `cli.enabled` is a projection of it, never the reverse.

    `cli_proposal` rather than SQLModel's default `cliproposal`: the ACs name
    the table, and the audit records quote it.

    Identity is `<project>:<relpath>:<command_group>` — path plus command
    group, NOT file content. A file edited in place keeps its identity (its
    `content_sha256` changes, which is an `updated` event, not a new
    proposal); a file moved to another directory becomes a new identity whose
    approval re-points the existing `cli` row.
    """
    __tablename__ = "cli_proposal"

    cli_identity: str = Field(primary_key=True)     # <project>:<relpath>:<group>
    project: str
    path: str                                       # <projects_root>/<project>/<relpath>, configured form
    command_group: str                              # typer/click app name, or "__main__"
    state: str = "proposed"                         # proposed|active|rejected|retired
    help_text: str = ""
    subcommands: str = "[]"                         # JSON list[str]
    content_sha256: str = ""
    slug: Optional[str] = None                      # set on approve, cleared when re-pointed
    first_seen_at: float = 0.0
    last_seen_at: float = 0.0
    updated_at: float = 0.0
