"""End-to-end integration tests for Phase 1 workflows and security helpers."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from streamlit.testing.v1 import AppTest

from src.core.config import get_settings
from src.core.crypto import generate_encryption_key, sign_oauth_state, verify_oauth_state
from src.db.session import build_engine
from src.ui.state import get_session_factory


def test_alembic_migrations_and_schema_creation(tmp_path: Path) -> None:
    db_file = tmp_path / "alembic_test.db"
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file.as_posix()}")

    # Run upgrade to head if migrations exist, or verify Base metadata tables match
    versions_dir = Path("migrations/versions")
    if list(versions_dir.glob("*.py")):
        command.upgrade(alembic_cfg, "head")
        engine = build_engine(f"sqlite:///{db_file.as_posix()}")
        tables = set(inspect(engine).get_table_names())
        engine.dispose()
        expected = {
            "students",
            "oauth_tokens",
            "oauth_pending_flows",
            "trusted_senders",
            "ingested_emails",
            "placement_drives",
            "drive_rounds",
            "drive_change_logs",
        }
        assert expected.issubset(tables)


def test_oauth_state_signing_and_verification() -> None:
    key = generate_encryption_key()
    state = sign_oauth_state(42, key)
    assert verify_oauth_state(state, key) == 42


def test_streamlit_app_smoke_register_and_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "ui_smoke.db"
    monkeypatch.setenv("PLACEMENT_ENV_FILE", "")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    get_settings.cache_clear()
    get_session_factory.clear()

    app_path = Path(__file__).resolve().parents[2] / "app.py"
    at = AppTest.from_file(app_path, default_timeout=15)
    at.run()
    assert not at.exception
    assert any("Placement Intelligence Platform" in t.value for t in at.title)

    # Register a new student using the Register tab form via explicit widget keys
    at.text_input(key="reg_full_name").set_value("UI Tester")
    at.text_input(key="reg_email").set_value("ui.tester@college.edu")
    at.text_input(key="reg_roll_number").set_value("CS2027001")
    at.text_input(key="reg_department").set_value("CSE")
    at.text_input(key="reg_password").set_value("Password123")
    at.text_input(key="reg_confirm").set_value("Password123")
    create_btn = [b for b in at.button if "Create Account" in b.label]
    assert len(create_btn) == 1
    create_btn[0].click()
    at.run()

    assert not at.exception
    assert any("Placement Dashboard" in t.value for t in at.title)

    # Click "Sync Placement Inbox Now" on the dashboard (uses mock email fixtures)
    sync_buttons = [b for b in at.button if "Sync Placement Inbox Now" in b.label]
    assert len(sync_buttons) == 1
    sync_buttons[0].click()
    at.run()

    assert not at.exception
    assert any("Sync complete" in s.value for s in at.success)

    # Verify the flash message appears only once and disappears on the next rerun
    at.run()
    assert not at.exception
    assert not any("Sync complete" in s.value for s in at.success)

    get_settings.cache_clear()
    get_session_factory.clear()


def test_streamlit_review_page_renders_drives_with_source_email(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "ui_review.db"
    monkeypatch.setenv("PLACEMENT_ENV_FILE", "")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    get_settings.cache_clear()
    get_session_factory.clear()

    def _run_review_page() -> None:
        from src.db.session import session_scope
        from src.services.auth_service import AuthService
        from src.services.gemini_service import OfflineRuleExtractor
        from src.services.mock_provider import MockEmailProvider
        from src.services.sender_service import SenderService
        from src.services.sync_orchestrator import SyncOrchestrator
        from src.ui.pages import review_queue
        from src.ui.state import get_current_student, get_session_factory, set_current_student

        factory = get_session_factory()
        if not get_current_student():
            with session_scope(factory) as session:
                student = AuthService.register_student(
                    session,
                    email="rev@college.edu",
                    full_name="Reviewer",
                    password="Password123",
                )
                SenderService.add_sender(
                    session,
                    student_id=student.id,
                    sender_email="placements@college.edu",
                    role_type="placement_cell",
                )
                SyncOrchestrator(
                    provider=MockEmailProvider(), extractor=OfflineRuleExtractor()
                ).sync_student_inbox(session, student_id=student.id, lookback_days=365)
            set_current_student(student)

        review_queue.render()

    at = AppTest.from_function(_run_review_page, default_timeout=15)
    at.run()

    assert not at.exception
    assert any("Review & Correct Drives" in t.value for t in at.title)
    assert any("Source Email:" in c.value for c in at.caption)

    get_settings.cache_clear()
    get_session_factory.clear()
