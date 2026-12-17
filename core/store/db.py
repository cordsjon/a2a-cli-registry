from contextlib import contextmanager
import portalocker
from sqlmodel import SQLModel, Session, create_engine
from sqlalchemy.pool import StaticPool
from core.store.migrations import ensure_work_status_columns, migrate_description_provenance


def init_db(path: str):
    """Create the engine and all tables. Fail-closed: any error propagates,
    no half-created schema is silently accepted.

    Thread-safe config: the `serve` command holds ONE Session for the server
    lifetime while FastAPI runs sync `def` endpoints in an anyio threadpool.
    StaticPool reuses a single connection across threads and
    check_same_thread=False permits cross-thread use — without this, concurrent
    requests raise sqlite3.ProgrammingError. Mirrors the test db fixture config.
    """
    engine = create_engine(
        f"sqlite:///{path}",
        connect_args={"check_same_thread": False, "timeout": 5.0},
        poolclass=StaticPool,
    )
    # Take the write lock only when the migration has work to do: an
    # already-migrated DB must open for read-only commands (serve, probe,
    # okf-produce, remediate) while populate or backfill holds the lock.
    # migrate_description_provenance re-checks the column inside the lock.
    connection = engine.raw_connection()
    try:
        cli_columns = {r[1] for r in connection.execute('PRAGMA table_info(cli)')}
        if cli_columns and 'description_provenance' not in cli_columns:
            connection.execute('BEGIN IMMEDIATE')
            migrate_description_provenance(connection)
            connection.commit()
    except Exception:
        connection.rollback()
        connection.close()
        engine.dispose()
        raise
    connection.close()
    SQLModel.metadata.create_all(engine)   # idempotent, transactional per-table
    ensure_work_status_columns(path)
    return engine


@contextmanager
def get_session(engine):
    with Session(engine) as session:
        yield session


def session_factory(engine):
    """Return a zero-arg callable that yields a fresh context-managed Session.

    Used by the HTTP server for per-request sessions (each request gets its own
    Session on the shared StaticPool connection — proper isolation without a
    process-lifetime shared Session)."""
    def _make():
        return get_session(engine)   # contextmanager -> use as `with _make() as s:`
    return _make


@contextmanager
def with_file_lock(path: str):
    """Cross-platform advisory lock (portalocker, not fcntl)."""
    with open(path, "a") as fh:
        portalocker.lock(fh, portalocker.LOCK_EX)
        try:
            yield
        finally:
            portalocker.unlock(fh)


@contextmanager
def try_file_lock(path: str):
    """Non-blocking sibling of `with_file_lock`: yields True when the exclusive
    lock was acquired, False when another process holds it.

    `with_file_lock` calls `portalocker.lock(fh, LOCK_EX)`, which BLOCKS. A
    scan that wants to report `locked` and leave the DB alone can never use
    it — a blocking acquire eventually succeeds and the outcome is never
    observed. Hence LOCK_EX | LOCK_NB and a False yield, with the unlock in
    `finally` guarded so a failed acquire is not unlocked.
    """
    with open(path, "a") as fh:
        acquired = False
        try:
            portalocker.lock(fh, portalocker.LOCK_EX | portalocker.LOCK_NB)
            acquired = True
        except portalocker.LockException:
            acquired = False
        try:
            yield acquired
        finally:
            if acquired:
                portalocker.unlock(fh)
