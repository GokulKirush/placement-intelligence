"""SQLAlchemy engine and session management supporting SQLite and PostgreSQL."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from src.core.config import get_settings
from src.db.base import Base


def build_engine(database_url: str | None = None) -> Engine:
    """Create a SQLAlchemy engine configured for SQLite or PostgreSQL."""
    url = database_url or get_settings().database_url
    is_sqlite = url.startswith("sqlite")

    connect_args: dict[str, object] = {}
    if is_sqlite:
        connect_args["check_same_thread"] = False
        prefix = "sqlite:///"
        if url.startswith(prefix):
            raw_path = url[len(prefix) :]
            if raw_path and raw_path != ":memory:":
                Path(raw_path).parent.mkdir(parents=True, exist_ok=True)

    engine = create_engine(
        url,
        connect_args=connect_args,
        pool_pre_ping=not is_sqlite,
        future=True,
    )

    if is_sqlite:
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection: object, _connection_record: object) -> None:
            cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.close()

    return engine


def _ensure_ingested_email_columns(engine: Engine) -> None:
    """Safely add Phase 1 retry/error columns to pre-existing dev databases."""
    inspector = inspect(engine)
    if "ingested_emails" not in inspector.get_table_names():
        return
    existing = {col["name"] for col in inspector.get_columns("ingested_emails")}
    stmts: list[str] = []
    if "retry_count" not in existing:
        stmts.append("ALTER TABLE ingested_emails ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
    if "last_error" not in existing:
        stmts.append("ALTER TABLE ingested_emails ADD COLUMN last_error VARCHAR(300)")
    if stmts:
        with engine.begin() as conn:
            for sql in stmts:
                conn.execute(text(sql))


def init_db(engine: Engine | None = None) -> Engine:
    """Create all tables if they do not exist (convenience for dev/tests)."""
    target_engine = engine or build_engine()
    Base.metadata.create_all(bind=target_engine)
    _ensure_ingested_email_columns(target_engine)
    return target_engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Return a configured sessionmaker bound to the provided engine."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Provide a transactional scope around a series of database operations."""
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
