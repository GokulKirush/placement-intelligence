# AI-Powered Placement Intelligence Platform

A multi-student web application built with **Python**, **Streamlit**, **SQLAlchemy**, **Gmail API (OAuth 2.0)**, and **Gemini API** that monitors college placement emails, extracts structured drive announcements, detects schedule updates and duplicates, and tracks registration, attendance, round-wise results, and placement history.

> **Current Release:** **Phase 1 — Core Placement Management System**  
> Phase 2 (AI performance analytics with Plotly, personalised study plans, WhatsApp Business notifications, and Google Calendar integration) is deferred until Phase 1 is verified and checkpointed.

---

## Features Implemented (Phase 1)

1. **Student Accounts & Isolation**: Registration and login with Argon2 password hashing; every database record and query is strictly scoped by `student_id`.
2. **Individual Gmail OAuth 2.0 Connection**: Read-only (`gmail.readonly`) integration with HMAC-signed CSRF state validation and Fernet-encrypted token storage at rest.
3. **Trusted Sender Prioritisation**: Students configure HOD, placement-cell, and coordinator email addresses. Emails from trusted senders bypass classification and go straight to structured extraction.
4. **Gemini Classification & Extraction**: Non-trusted emails are screened by Gemini to filter out promotions/noise, then structured fields (`company_name`, `job_role`, `package_details`, `eligibility_criteria`, `drive_date`, `registration_deadline`, `job_description`, `selection_rounds`) are extracted via Pydantic-validated JSON schemas.
5. **Mock & Offline Mode**: Automatically supports realistic mock email fixtures (`data/mock_emails/sample_inbox.json`) and an explicit offline rule-based extractor when live Gmail or Gemini credentials are not yet configured.
6. **Duplicate & Schedule Change Detection**: Matches follow-up emails by Gmail thread ID or normalised company + role, merging duplicates and flagging date/deadline updates in `drive_change_logs`.
7. **Review, Track & History UI**:
   - **Dashboard**: Upcoming drives, deadline countdowns, schedule-change alerts, and one-click inbox sync.
   - **Review & Edit Drives**: Side-by-side inspection with cleaned source email text, editable drive fields, round editor, and manual drive creation.
   - **Drive & Round Tracker**: Track registration (`not_registered`, `registered`, `opted_out`), attendance (`pending`, `attended`, `not_attended`), final outcome, and manual round-wise results (`cleared`, `failed`, `pending`, `not_attended`).
   - **Placement History**: Summary metrics and filterable archive of completed drives.

---

## Project Structure

```text
Placement_intelligence/
├── app.py                        # Streamlit entry point & auth gate
├── alembic.ini                   # Alembic migration config
├── pyproject.toml                # Project dependencies & test/lint config
├── .env.example                  # Environment variable template
├── data/mock_emails/             # Mock inbox JSON fixtures
├── migrations/                   # Alembic migration scripts
├── src/
│   ├── core/                     # Config, Fernet/HMAC crypto, logging
│   ├── db/                       # SQLAlchemy 2.0 models, session, repositories
│   ├── schemas/                  # Pydantic DTOs & Gemini structured schemas
│   ├── services/                 # Auth, Senders, Gmail/Mock, Gemini, Dedup, Drives
│   └── ui/                       # Streamlit state & pages
└── tests/                        # Unit and integration tests
```

---

## Setup Instructions

### 1. Create Virtual Environment & Install Dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

### 2. Configure Environment Variables

Copy `.env.example` to `.env`:

```powershell
Copy-Item .env.example .env
```

Generate a `TOKEN_ENCRYPTION_KEY`:

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Fill in `.env`:
- `TOKEN_ENCRYPTION_KEY`: Required for encrypting OAuth tokens and signing OAuth state.
- `GEMINI_API_KEY`: Optional for mock testing; required for live Gemini AI classification/extraction (get one from Google AI Studio).
- `GOOGLE_CLIENT_ID` & `GOOGLE_CLIENT_SECRET`: Optional for mock mode; required for live Gmail OAuth 2.0.
- `DATABASE_URL`: Defaults to `sqlite:///data/placement_intelligence.db` (can be switched to PostgreSQL `postgresql+psycopg://...`).

### 3. Initialize / Migrate Database

```powershell
alembic upgrade head
```

*(Note: `app.py` also initializes tables automatically on startup for local SQLite development.)*

### 4. Google Cloud Configuration (For Live Gmail OAuth 2.0)

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create/select a project.
2. Enable the **Gmail API**.
3. Configure **OAuth consent screen**:
   - User Type: **External** (or Internal for a single college Workspace).
   - Add Scopes:
     - `https://www.googleapis.com/auth/gmail.readonly`
     - `openid`
     - `https://www.googleapis.com/auth/userinfo.email`
   - While in **Testing** status, add student Gmail addresses under **Test users** (up to 100 users).
4. Go to **Credentials -> Create Credentials -> OAuth client ID**:
   - Application type: **Web application**
   - Authorized redirect URI: `http://localhost:8501/` (must match `GOOGLE_REDIRECT_URI` in `.env`).
5. Copy Client ID and Client Secret into `.env`. Never commit `.env` or downloaded `client_secret*.json` files.

---

## Running the Application

```powershell
streamlit run app.py
```

### Quick Start in Mock Mode (No API Credentials Required)
1. Register a student account on the login screen.
2. Go to **Settings & Gmail** and add `placements@college.edu` (`placement_cell`) and `hod.cse@college.edu` (`hod`) as trusted senders.
3. Go to **Dashboard** and click **Sync Placement Inbox Now**.
4. Review extracted drives in **Review & Edit Drives**, track rounds in **Drive & Round Tracker**, and view completed outcomes in **Placement History**.

---

## Running Tests & Linter

```powershell
pytest
ruff check src tests app.py
```

---

## Security & Privacy Notes

- Gmail passwords are never requested or stored.
- Only read-only Gmail access (`gmail.readonly`) is requested.
- OAuth access/refresh tokens are encrypted at rest with Fernet (`TOKEN_ENCRYPTION_KEY`).
- `.gitignore` excludes `.env`, `*.db`, `client_secret*.json`, and token files.
- Untrusted email HTML is stripped of scripts/styles and never rendered with raw HTML injection.
