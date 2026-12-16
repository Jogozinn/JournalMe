# JM-AL01 — account lifecycle and promotion

JM-AL02 completed real desktop/mobile browser validation and fixed registration
retry, date, financial-refresh and responsive-form defects. See the
[functional checkpoint](recovery/JM-AL02_CHECKPOINT.md) and
[production release procedure](ACCOUNT_LIFECYCLE_RELEASE.md). No live migration or
deployment was performed; the schema remains revision 0018 for this feature.

Implemented as an extension of `TradingAccount`, with a promotion relationship
between separate accounts. No ledger, execution identity, source mapping, queue,
ingestion cursor, deduplication, reconstruction or authorization rule is changed.

## Model and compatibility

- `stage`: evaluation, funded, live, or trading (ordinary personal/simulated accounts).
  A null stored stage derives from the existing account type. Live successors keep
  the legacy funded account type and have an explicit live stage.
- `outcome`: pending, passed, failed. Null derives from legacy passed/blown status.
- `account_status` in API responses describes active, closed or archived separately
  from stage and outcome. Existing `active`, `account_type` and `lifecycle_status`
  fields remain available. Archiving does not change the outcome or hide history
  from the journey.
- Optional `stage_started_on`, `evaluation_fee`, `activation_fee` record user-known
  dates and total fees in that account's currency. Null means unknown, not zero.
- `account_promotions` links predecessor and successor, with a promotion date and
  the predecessor's previous outcome/status for correction. Unique constraints
  prevent duplicate outgoing/incoming links. A database check rejects self-links;
  service validation rejects cycles, wrong stages, future dates and inconsistent
  journey chronology. All referenced accounts must belong to the current user.
  PostgreSQL enables RLS without browser client policies, following the existing
  server-managed `auth_identities` pattern. Access uses the existing privileged
  backend database role.
- Promotion requires active accounts and a nonfailed predecessor. It supports
  evaluation → funded and funded → live; each successor retains its own balance,
  broker identity, execution ledger, drawdown and statistics.
- Lifecycle edits, promotions, link corrections, archive and restore operations
  use the existing audit events. Payout receipts use the existing payout audit.

The existing account creation and preset wizard creates new successors. Creating
an account does not confirm a promotion: the user still selects the successor,
date and passing outcome. New live accounts use the custom workflow because the
existing catalog has no live preset. Existing linked stages cannot be changed by
account edits or an incompatible preset. Correct the relationship first.

## Workflow

1. On Accounts, choose **Promote to Funded** or **Promote to Live**, or open Manage
   and the Account journey section.
2. Select an existing eligible successor, or create one with the existing wizard.
3. Review detected NinjaTrader sources. **Review and authorize connections** opens
   the existing Connections page for explicit source mapping/authorization. No
   name-based promotion or authorization occurs.
4. Confirm the date and Passed outcome. The predecessor becomes passed; no records
   or broker connections move to the successor.
5. To repair a wrong relationship, open the predecessor's **Correct this promotion
   link**, enter a reason and remove it. This restores the prior predecessor
   outcome/status and records the old relationship in the audit log. Then select
   the correct successor. Removing a link never deletes either account or ledger.

Previously authorized evaluation sources continue accepting delayed historical
uploads into that evaluation account after promotion. A funded/live source needs
its own explicit mapping through the existing installation. Promotion does not
install/reconfigure the AddOn, clear queues, rewind cursors, reassign connections,
replay historical fills or change late-fill quarantine behavior.

## Analytics and earnings

Accounts shows an account-wide lifecycle comparison. Account details shows its
connected journey, promotions, dates, events and per-account drawdown/performance.
Analytics links to the selected account's journey; the selector shows its stage.

`GET /api/v1/account-journeys` returns all owned accounts, including archived
attempts. `?account_id=<UUID>` returns only the connected journey and its summary.
It reuses the existing deterministic trade metrics, balance resolution and
accounting exclusion filters. Stage comparisons combine trading performance only;
they do not create a combined equity balance or drawdown across separate accounts.
Currencies are summarized separately without exchange-rate assumptions.

Evaluation attempts, passes, failures, linked funded accounts earned and stage
performance use recorded account classifications and outcomes. Time to pass is
shown only when an explicit stage start and promotion date exist. Evaluation P&L
is trading performance and never contributes to actual earnings.

For an approved payout, record its **actual received amount** and receipt date in
the existing payout history. Approval, requested amounts, profit split estimates
and simulated profits do not establish actual receipt. Both receipt fields are
required together; receipt dates must fall between approval and today. Clearing
the receipt date through the existing payout PATCH also clears its amount.

Actual net earnings = confirmed funded/live receipts − recorded evaluation fees
− recorded funded/live activation fees, within the selected journey or all-account
scope and currency. Missing receipt information or any required fee keeps the
corresponding total/actual earnings unknown. Fee inputs accept explicit zero when
no fee was charged. Historical fees and receipts are never backfilled by guessing.
This is a recorded-cash summary, not a broker statement or tax calculation.

## API and Waverr contracts

- Existing account APIs return additive effective lifecycle metadata. The list
  also returns `successor_account_id` for eligible promotion actions.
- `POST /api/v1/accounts/{predecessor_id}/promotion` accepts
  `{"successor_id":"<UUID>","promoted_on":"YYYY-MM-DD","outcome":"passed"}`.
- `DELETE` on the same route requires `{"reason":"Correction reason"}`.
- Existing account PATCH accepts stage, outcome, stage start and optional fees.
- Existing payout PATCH accepts optional `received_date` and `received_amount`;
  its approval/cycle-closing behavior is preserved.
- The private archive adds promotion, payout and payout-cycle tables and retains
  the existing archive schema version.
- Research Pack **v3** keeps its manifest, account identity, dataset counts and
  ledger scope. `dataset/account_state.json` adds effective lifecycle metadata
  and `lifecycle.promotions`. Linked account IDs are history references; their
  trades are not included in the selected account's pack.
- The existing Waverr Core v3 reader accepts the additive metadata. Waverr Lab
  continues reading Core's research interfaces. No downstream code or trading
  authority is changed.

## Migration and revision investigation

New Alembic revision **0018**, parent **0017**, adds five nullable account columns,
two nullable payout receipt columns and the relationship table. It contains no
account backfill, ledger UPDATE/DELETE, broker DDL, cursor reset or mapping change.
Downgrade refuses to discard populated lifecycle metadata or active links; retain
0018 for application rollback after use, including the migration-aware startup gate.

Read-only inspection on December 15, 2026 found:

| Database | Revision | Treatment |
| --- | --- | --- |
| Root `journalme.db` | 0006 | Historical file; left unchanged, not selected as backend fallback |
| `backend/journalme.db` | 0017 | Current backend SQLite; copied through SQLite backup API |
| Configured hosted PostgreSQL | 0017 | Read-only transaction queried revision only; no migration |

The December 14 ecosystem checkpoint's local 0015 observation is stale. The
current source graph already includes 0016 bridge mapping and 0017 accounting
audit revisions. No version was stamped, reset or overwritten. `0018` was applied
only to isolated copies/test databases. The safe launcher correctly refuses to
start this new release against an unchanged 0017 database.

Rehearsal evidence: `backups/jm-al01-rehearsal-final/account-lifecycle.report.json`.
The tool compared every preexisting table's original column values and row counts,
ran integrity/foreign-key checks and confirmed no new violations. A separate
PostgreSQL 17 loopback test rehearsed 0017 → 0018 with synthetic legacy accounts,
then verified promotion preserves a predecessor trade and broker connection.
Both temporary PostgreSQL clusters were stopped. They contain synthetic data.

## Exact local startup and verification

Use a new isolated copy for review. Run from the repository root in PowerShell:

```powershell
$env:PYTHONPATH = 'backend'
.\.venv\Scripts\python.exe backend/tools/rehearse_account_lifecycle.py `
  --source backend/journalme.db `
  --copy backups/jm-al01-review/account-lifecycle.sqlite3
$env:DATABASE_URL = 'sqlite:///D:/PythonProjects/JournalMe/backups/jm-al01-review/account-lifecycle.sqlite3'
$env:JOURNALME_DATA_PROVIDER = 'local'
$env:JOURNALME_STORAGE_PROVIDER = 'local'
$env:JOURNALME_STORAGE_PATH = 'D:/PythonProjects/JournalMe/backups/jm-al01-review/storage'
$env:JOURNALME_AUTO_MIGRATE = 'false'
$env:JOURNALME_BOOTSTRAP_LOCAL_DATA = 'false'
$env:JOURNALME_API_PORT = '8067'
$env:JOURNALME_CORS_ORIGINS = 'http://localhost:3071'
.\start_journalme_backend.ps1
```

The copy path must not already exist. Run the tool with a new review directory
when repeating. The storage directory is isolated and does not copy private
attachments. Existing screenshots are therefore unavailable in this review setup.
The local auth adapter uses the existing configured local user; it does not
impersonate hosted users copied into another environment.

In a second terminal, select the local API explicitly:

```powershell
Set-Location D:/PythonProjects/JournalMe/frontend
$env:NEXT_PUBLIC_JOURNALME_API_URL = 'http://127.0.0.1:8067/api/v1'
npm.cmd run dev -- --port 3071
```

The review uses alternate ports so the existing local services can remain running.
Open `http://localhost:3071/accounts`. Add two disposable custom accounts with
evaluation/funded stages, promote, verify separate trades/balances, remove the
link with a correction reason, and link it again. On the funded account, create
a live successor with the same wizard. Verify promotion dates/events and the
Analytics journey link. Reviewing detected accounts must not authorize anything
until the existing Connections authorization is explicitly confirmed.

For a future authorized database upgrade, follow the backup/restore gates in
`PRODUCTION_RELEASE_OPERATIONS.md`, verify the selected target is at 0017, then
run `python -m app.migrations upgrade` and `python -m app.migrations check` from
backend. Do not start the new application against a live target before that
release gate. This implementation does not authorize or perform deployment.

## Regression commands

From the repository root (normal terminal with subprocess/temp directory access):

```powershell
$env:PYTHONPATH = 'backend'
.\.venv\Scripts\python.exe -m pytest backend/tests/test_account_promotions.py `
  backend/tests/test_account_promotion_migration.py backend/tests/test_account_management.py `
  backend/tests/test_account_lifecycle_migration.py backend/tests/test_accounting_revision_migration.py `
  backend/tests/test_migration_gate.py backend/tests/test_wr02b_sqlite_bridge_migration.py `
  backend/tests/test_ninjatrader_bridge.py backend/tests/test_broker_foundation.py `
  backend/tests/test_balance.py backend/tests/test_phase2.py backend/tests/test_presets.py `
  backend/tests/test_import_commit.py backend/tests/test_cross_source_reconciliation.py `
  backend/tests/test_trade_ledger.py backend/tests/test_waverr_research_export.py -q
Set-Location frontend
npm.cmd test
npm.cmd run typecheck
npm.cmd run build
```

The PostgreSQL test is optional unless a disposable server is prepared. Set
`JM_AL01_TEST_POSTGRES_URL` to a new empty **loopback** database named `jm_al01_*`,
then run `backend/tests/test_account_promotion_postgres.py`. It refuses remote or
nonempty targets and never resets a database. It verifies the reviewed parent
schema transition, not provider-specific Supabase policies or a full hosted restore.

Results and the exact changed-file inventory are retained in
`docs/recovery/JM-AL01_CHECKPOINT.md`.
