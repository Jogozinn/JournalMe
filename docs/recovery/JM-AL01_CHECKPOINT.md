# JM-AL01 development checkpoint — December 15, 2026

Status: implemented and locally validated; not deployed. No live database,
production service, broker installation, authorization, queue or cursor changed.
Existing unrelated uncommitted work remains in the shared checkout.

## Completed behavior

- Existing accounts gain stage/outcome metadata with legacy-compatible defaults.
  Ordinary personal/simulated accounts retain their types and histories.
- Evaluation → funded → live uses explicit promotion relationships and dates.
  Registered successors and the existing creation/preset wizard are supported.
- Promotion marks the predecessor passed. Closing/archiving it preserves that
  outcome. Audit-backed unlink/correction retains all account and ledger records.
- Ownership, stage, duplicate, self-link, cycle and chronology validation protects
  promotion. PostgreSQL serializes owner lifecycle edits; database uniqueness
  protects concurrent duplicate links. Linked stage edits/incompatible presets
  are rejected. RLS prevents browser clients bypassing the promotion service.
- Existing NinjaTrader discovery and explicit authorization remain the only
  connection workflow. Delayed uploads and repeated IDs remain source-specific.
- Journey analytics uses existing deterministic metrics, balance resolution and
  accounting exclusions. Account balances/drawdowns remain separate; stage
  comparisons and cash summaries remain currency-specific.
- Actual earnings use explicitly confirmed receipt amounts/dates and recorded
  fees, never evaluation P&L or payout approval estimates. Missing data is unknown.
- Existing Accounts, details, selector and Analytics navigation expose the journey
  using established components and dark-theme tokens.
- Research Pack v3 remains account-owned and accepts additive lifecycle metadata.
  The original Core consumer accepted an actual emitted synthetic linked-account
  pack; Lab's Core research boundary and all trading authority remain unchanged.

## Database findings and rehearsal

Read-only inspection found root SQLite **0006**, backend SQLite **0017**, and
configured hosted PostgreSQL **0017**. The December 14 ecosystem checkpoint's
backend **0015** observation is stale. No revision was stamped or original schema
changed. New **0018** depends on 0017 and adds nullable metadata, receipts and the
promotion table. PostgreSQL also enables RLS on that new server-managed table.

`backups/jm-al01-rehearsal-final/account-lifecycle.report.json` records an upgrade
of a SQLite backup copy: original columns/rows in every existing table unchanged,
integrity OK, zero prior/new foreign-key violations. Real PostgreSQL 17 separately
verified the reviewed parent transition, preserved synthetic legacy rows, kept
trades/connections independent after promotion and enabled RLS with no client
policies. Temporary clusters under `backups/jm-al01-postgres*` were stopped.

## Validation results

| Check | Result / evidence |
| --- | --- |
| Relevant backend/account/migration/broker/import/accounting/export selection | **84 passed**, `backups/jm-al01-verified-tests.xml` |
| Real isolated PostgreSQL 17 migration/promotion/RLS test | **1 passed**, `backups/jm-al01-postgres-final.xml` |
| Frontend suite | **32 passed** across 13 files |
| Final journey UI regression rerun | **4 passed**, included in the 32 above |
| TypeScript / targeted frontend ESLint | Passed |
| Production Next.js build | Passed, including type/lint checks and all 32 routes |
| Ruff on new Python implementation, migration, tests and rehearsal tool | Passed |
| Git whitespace check | Passed |
| Original Waverr Core v3 read-only consumer | Accepted `backups/jm-al01-core-contract/lifecycle-research-v3.zip` |

Initial sandbox runs hit Windows esbuild subprocess and pytest temporary-directory
permissions; authorized test runs with working process/filesystem access completed.
Two new test fixture issues (cleanup and a non-catalog preset key) were fixed and
the affected suites rerun successfully. No existing assertions were weakened.
The existing Starlette/httpx test-client deprecation warning remains.

## Changed files for this feature

Backend:

- `backend/app/models.py`
- `backend/app/schemas.py`
- `backend/app/api/router.py` (existing unrelated diagnostics edits retained)
- `backend/app/api/phase2.py`
- `backend/app/services/account_lifecycle.py` (new)
- `backend/app/services/presets.py`
- `backend/alembic/versions/0018_account_promotions.py` (new)
- `backend/tests/test_account_promotions.py` (new)
- `backend/tests/test_account_promotion_migration.py` (new)
- `backend/tests/test_account_promotion_postgres.py` (new)
- `backend/tools/rehearse_account_lifecycle.py` (new)
- `supabase/rls.sql`

Frontend:

- `frontend/src/components/account-journey.tsx` (new)
- `frontend/src/components/account-journey.test.tsx` (new)
- `frontend/src/components/preset-wizard.tsx`
- `frontend/src/components/app-shell.tsx`
- `frontend/src/lib/types.ts`
- `frontend/src/app/accounts/page.tsx`
- `frontend/src/app/accounts/[id]/page.tsx`
- `frontend/src/app/analytics/page.tsx`
- `frontend/src/app/globals.css`

Documentation:

- `docs/ACCOUNT_LIFECYCLE.md` (new; exact startup/regression instructions)
- `docs/ARCHITECTURE.md` (existing unrelated WR-02A notes retained)
- `docs/DATA_EXPORT.md`
- `docs/DATA_OWNERSHIP.md`
- `docs/PRODUCTION_RELEASE_OPERATIONS.md` (existing unrelated notes retained)
- `docs/recovery/JM-AL01_CHECKPOINT.md` (this file)

Generated private test/rehearsal artifacts remain under ignored `backups/`.
Production builds regenerate `frontend/next-env.d.ts`; its development `.next-dev`
reference was restored afterward to preserve the preexisting development setup.
No dependencies were added, no commit/PR was created, and no deployment occurred.

## Limits and next release gate

Historical stage starts, fees and received payouts require explicit user data.
Unknowns remain visible rather than being inferred from dates, account names,
balances or approval estimates. Fees are recorded totals per applicable account,
not a new billing ledger. Pass time measures recorded start to promotion date.
Stage comparisons do not create combined balances or combined drawdown.

The PostgreSQL rehearsal used synthetic data; it is not a hosted Supabase restore,
RLS role rollout or production end-to-end certification. No live NinjaTrader
activity or deployed browser/Electron session was exercised. The existing v3
consumer was inspected/run locally; no downstream application was redesigned.

Use the isolated review/startup commands in `docs/ACCOUNT_LIFECYCLE.md` for manual
UI review. Existing backend/hosted databases remain at 0017; the new application
correctly requires 0018. A future operator must separately approve the existing
backup/restore, migration and deployment gates. Do not deploy automatically.
