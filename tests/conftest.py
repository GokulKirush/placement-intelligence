"""Shared pytest fixtures for isolated unit and integration tests."""

from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from src.core.crypto import TokenCipher, generate_encryption_key
from src.db.session import build_engine, create_session_factory, init_db


@pytest.fixture()
def encryption_key() -> str:
    """Provide a fresh valid Fernet key per test."""
    return generate_encryption_key()


@pytest.fixture()
def token_cipher(encryption_key: str) -> TokenCipher:
    """Provide a TokenCipher initialized with a test key."""
    return TokenCipher(encryption_key)


@pytest.fixture()
def db_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    """Create an isolated temporary SQLite database and return its session factory."""
    db_path = tmp_path / "test_placement.db"
    engine = build_engine(f"sqlite:///{db_path.as_posix()}")
    init_db(engine)
    factory = create_session_factory(engine)
    yield factory
    engine.dispose()


@pytest.fixture()
def db_session(db_session_factory: sessionmaker[Session]) -> Session:
    """Provide a transactional SQLAlchemy session rolled back/closed after test."""
    session = db_session_factory()
    try:
        yield session
    finally:
        session.close()
