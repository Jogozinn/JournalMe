# Architecture

JM-AL01 account lifecycle extends the existing account model and services.
Promotion links preserve separate ledgers and broker source identities; see
[account lifecycle](ACCOUNT_LIFECYCLE.md) for contracts, migration and verification.

JournalMe is a monorepo with a Next.js App Router client and a FastAPI API.
PostgreSQL is the production system of record; SQLite is supported for local
development and tests.

## Boundaries

- `frontend/` owns presentation, responsive navigation, PWA metadata, and typed
  API access. Production screens do not contain demo trade arrays.
- `backend/app/api/` is the HTTP boundary.
- `backend/app/services/importer.py` detects and parses source reports.
- `backend/app/services/reconciliation.py` turns report rows into canonical
  records without discarding source evidence.
- `backend/app/models.py` is the relational system of record.
- `backend/app/storage.py` is the local file-storage implementation behind a
  small storage interface.

The local authentication adapter resolves a seeded single user. The dependency
is intentionally isolated so Auth.js, Clerk, or Supabase Auth can replace it
without changing domain services.

## Data flow

1. A multi-file upload creates one pending `ImportSession`.
2. Files are hashed, safely stored, detected by headers, and previewed.
3. Commit reparses all files and executes reconciliation inside one database
   transaction.
4. Unique constraints and stable fingerprints make overlapping imports
   idempotent.
5. Dashboard, calendar, analytics, trade review, and timeline queries read the
   normalized records and journals.

Money and prices use `Decimal` end to end. Source timestamps are interpreted in
the trading account timezone and stored as timezone-aware UTC values.

## WR-02A local integration alignment (2026-12-14)

`backend/app/local-services.json` supplies API 8066, browser 3070, desktop web 3066, API prefix and bridge freshness defaults. Backend Python, desktop service managers and browser/start scripts read those defaults while retaining explicit environment overrides. Desktop packaging includes that non-secret file; the frontend Docker build uses repository-root context with an allowlisted `.dockerignore` to include it. Backend container bind/publish ports now agree at 8066. Public frontend overrides remain build-time settings.

SQLite/storage fallbacks resolve beneath backend rather than process CWD. Safe launchers/desktop/compose default automatic migrations and local bootstrap off; existing schema-check and controlled migration services remain the authority. No local/hosted schema or account rows were changed. Broker diagnostics separate heartbeat freshness, source-level active batches and installation failure history; later source success does not prove complete broker coverage.

Research Pack v3 remains the explicit account-owned export into Core. Lab accesses Core's research interfaces and has no direct JournalMe accounting database access or trading authority. Contract/runbook: `D:\PythonProjects\Waverr\docs\INTEGRATION_CONTRACTS_WR02A.md`; release evidence: `D:\PythonProjects\Waverr\docs\recovery\2026-12-14\WR-02A_IMPLEMENTATION.md`.

## WR-02B local migration and evidence boundary (2026-12-15)

Reviewed SQLite 0016 now uses batch alteration for FK/unique constraints, and explicit migration Settings reach Alembic. The backed-up backend-local store was safely migrated 0015→0017 with all prior column values preserved; root SQLite and hosted PostgreSQL were untouched. Auto migration/bootstrap remain disabled.

HTTP 409 was resolved by the user authorizing account 0009; authorization/conflict logic is unchanged. Hosted read-only comparison found twelve accepted executions, three already-persisted round trips and no duplicate IDs/account mismatches, but fees/history completeness and current heartbeat remain unverified/stale. Research Pack v3 was actually imported/replayed through Core/Lab with reconciliation warnings retained.

Concurrent local account-promotion models/migration 0018 appeared during the overnight pause; they are preserved outside WR-02B. Current-model hosted reads fail on missing `trading_accounts.stage` against 0017. Health/startup is not proof of account-route compatibility. Do not implicitly apply 0018 or replace hosted account data. See Core `docs/recovery/2026-12-14/WR-02B_IMPLEMENTATION.md` for measured results and startup instructions.

## WR-02C diagnostic alignment (2026-12-15)

The existing bridge diagnostic distinguishes parent installation heartbeat from per-account discovery and execution sync. A quiet/not-recently-discovered account must not imply the installation stopped. Pending/removed/revoked source authorization and unknown execution/fee completeness remain independent. The existing route supplies parent heartbeat/status to the existing health service; Connections uses those meanings without a new transport or account ledger.

Current source 0018 remains JM-AL01 source-only; backend/hosted live schemas remain 0017. WR-02C verified a disposable SQLite upgrade and current contracts, but did not migrate or restart live account services into 0018. Additive lifecycle metadata preserves Research Pack v3 identity and existing Core/Lab consumers. Companion manifest 0.8.2 is packaged separately for review; actual Chrome auth/capture commissioning remains manual. See `D:\PythonProjects\Waverr\docs\recovery\2026-12-14\WR-02C_IMPLEMENTATION.md`.
