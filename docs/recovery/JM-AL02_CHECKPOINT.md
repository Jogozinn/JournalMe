# JM-AL02 — functional validation and release readiness

Date: December 15, 2026, America/New_York. Screenshot filenames use December 16 UTC.
Baseline: [JM-AL01 checkpoint](JM-AL01_CHECKPOINT.md), shared working tree on base
commit `6cca96ec1ff596c1d0dbef4a601f2e848c6b9e6b`. No commits or deployment were made.

**Readiness: local release candidate validated. Production execution remains
gated** by owner approval, identified deployment artifacts/public build settings,
provider backup/restore evidence and hosted backend-role/auth verification.
The exact [release procedure](../ACCOUNT_LIFECYCLE_RELEASE.md) covers those gates,
migration, deployment verification and rollback. It does not authorize execution.

## Isolation and data preservation

- SQLite backup API copied `backend/journalme.db` (0017) into
  `backups/jm-al02/review.sqlite3`; only this copy was upgraded to 0018.
- API ran at loopback port 8067 with automatic migration/bootstrap disabled and
  local synthetic identity `jm-al02@journalme.local`. Private storage was isolated.
- Frontend ran on port 3071, explicitly targeting that API. Distinct dev/build
  directories preserved existing local services/build caches.
- Existing copied users/accounts remained in the database but were not exposed in
  browser evidence. Every original copied row was hashed before fixtures, then
  checked after testing: all original values/rows remained present and unchanged.
  SQLite integrity passed and foreign-key violations remained zero.
- Live/primary databases were not migrated/reset/overwritten. Root SQLite remains
  0006; backend SQLite remains 0017. Hosted revision 0017 was last checked read-only
  in AL01; AL02 did not contact or modify hosted data.
- The simulated bridge used a new installation/key in the copy. Its key is kept
  only in an ignored private fixture file, never in screenshots or release docs.
  No installed AddOn, real broker configuration, queue or ingestion cursor changed.
- An unrelated concurrent broker-diagnostic edit and a separate validation build
  directory appeared in the shared checkout. They were preserved. A final focused
  broker/service-contract rerun passed 21 overlapping tests on the current source.

The review API/frontends and disposable PostgreSQL cluster were stopped after
validation. Isolated data, test reports and screenshots remain available. Next.js
generated `next-env.d.ts`/tsconfig references were restored to their captured
pre-test contents after checking no unrelated edits would be discarded.

## Real-scenario browser validation

Actual Chrome/Playwright CLI interactions exercised the existing application,
without mocked application data or an alternate UI implementation. Mobile used an
iPhone 13 touch/device context; viewport checks included 320/360/390/768/1440 pixels.

1. Created an evaluation fixture starting December 1. The real bridge HTTP routes
   ingested two execution round trips on December 2/3, net **$700 + $800 = $1,500**.
   Starting balance was explicitly set to a synthetic $50,000.
2. Discovered a separate pending funded NinjaTrader source. Discovery created no
   trading account and inferred no promotion relationship.
3. Registered the funded account through the browser's existing account wizard.
   In Connections, explicitly mapped/authorized that detected source to the one
   already-registered funded account.
4. Selected that funded record and confirmed December 3 as promotion date. The
   journey displayed **two elapsed days**, one evaluation pass and one funded
   account earned. Promotion did not change account count or any complete trade,
   broker connection or raw-event row.
5. Uploaded funded executions for **$1,000** and delayed original evaluation fills
   after promotion. Delayed fills stayed on evaluation; replay deduplicated; the
   evaluation's profit remained $1,500 and its balance $51,500. Queue telemetry of
   two uploads was not cleared by promotion or correction.
6. On mobile, removed the link with a required reason, linked a distinct explicit
   correction fixture and restored the original successor. The original funded
   trade, payout and authorized source stayed on the original funded account.
7. Created a live successor through the same wizard. A one-time simulated HTTP
   503 on profile save verified retry reused the saved account. Account count stayed
   five, and funded → live promotion completed. The final connected journey has
   three accounts/two links; the personal/correction fixtures remain separate.
8. Verified desktop/mobile selectors and historical analytics: evaluation $1,500,
   funded $1,000, live no trades. The ordinary personal account showed its own
   empty analytics rather than evaluation/funded data.
9. Exercised archive/restore and account-group creation without merging histories.
   The personal fixture retained its $10,000 starting/current balance and active
   state after restoration.

All monetary values other than the requested two-day/$1,500 scenario are explicit
synthetic inputs, not assertions about the owner's real balances, fees or payouts.

## Fees, payouts and synchronization checks

Browser inputs recorded $100 evaluation fee, $50 funded activation fee and an
explicit zero live activation fee. Before the live fee was known, actual earnings
correctly returned unknown; recording zero restored the complete summary.

A $500 request was approved using the configured 90% trader split ($450 estimate).
Approval alone left actual receipts/earnings unknown. Recording **$400 actually
received** yielded **$400 − $100 − $50 = $250 actual net earnings**. Neither the
$1,500 evaluation profit nor the $1,000 funded trading profit was substituted for
cash receipts. A separate $100 disposable request was rejected.

Receipt edits refreshed journey totals without reloading. A pending/approved $25
test deposit exercised the existing adjustment form: funded resolved balance and
selector both updated to **$50,525**, while trading profit stayed $1,000 and actual
earnings stayed $250. This balance includes the existing $500 approved payout
deduction; receipt amount changes do not create another balance deduction.

Live HTTP negative checks confirmed: missing bridge token **401**, discovered
unapproved source ingestion **409**, and remapping an authorized funded source to
the correction account **409**. Account count remained five. The existing broker
authorization, raw-event identity, deduplication and reconstruction rules were not
changed.

## Verified defects fixed

| Observed failure | Focused correction |
| --- | --- |
| Custom-rule registration sent `effective_date: null`, rejected after account creation; retry could create another account | Omit the invalid null so the existing server default applies; retain/reuse the created ID on retry, prevent changing plan/type midway through partial registration |
| Local evening promotion default was tomorrow in UTC and the API rejected it as future | Shared local-calendar date helper for lifecycle, payout and rule date inputs |
| Lifecycle summary did not refresh after receipt changes; selector retained pre-payout balance | Refresh existing account context after financial writes and reload journey data when that context/current account changes; keep form-reset behavior scoped to account navigation |
| Successful payout POST errored on `event.currentTarget.reset()` after `await` | Capture the form element before asynchronous work; fix the same verified pattern in account adjustments/groups |
| Journey table expanded the 390-pixel page to 445 pixels; cards overflowed at 320 pixels | Constrain intrinsic grid tracks, contain table scrolling, retain existing spacing/theme tokens |
| Receipt controls clipped the confirmation button and expanded mobile detail to 410 pixels | Reuse existing field styling and make the receipt form an adaptive grid; final page width matches viewport |
| Live wizard selection said Live but review said Funded | Review displays explicit successor stage while retaining the legacy compatible account type internally |
| Archived ordinary account was labeled active in its history row | Use archived label; clarify Accounts intro uses active rather than the separate live stage |
| Rollback artifact omitted `local-services.json` and documented only head 0016 | Package the startup gate's configuration, validate required compatibility files and derive/report the actual current migration head |

No parallel account system, new dependency, broker-rule change or unrelated screen
redesign was introduced. Existing unrelated uncommitted work was retained.

## Final validation results

| Validation | Result |
| --- | --- |
| Complete backend suite | **159 passed, 0 failed/errors/skipped**; includes real PostgreSQL 17 migration/RLS test, authorization/ingestion, accounting, imports, backup tooling and rollback packaging |
| Complete frontend suite | **37 passed** across 15 files |
| Final broker/service-contract rerun after concurrent diagnostic edit | **21 passed**, overlapping the backend suite |
| Electron shell tests | **13 passed** across five suites; desktop TypeScript passed |
| Frontend TypeScript / targeted ESLint | Passed |
| Production Next.js standalone build | Passed, with type/lint checks, 32 static pages generated and dynamic routes built |
| Packaged standalone browser runtime | Passed receipt edits, selector isolation and seven existing route smoke tests; no uncaught errors or console warnings/errors |
| Responsive Accounts / receipt views | No page overflow at 320, 360, 390, 768 and 1440 pixels; table overflow remains inside its scroll container |
| Original Waverr Core v3 consumer | Accepted both actual isolated HTTP research exports; evaluation dataset three trades, funded one, with no cross-account ledger mixing |
| Rollback artifact execution | Previous application plus current gate/graph started read-only on isolated 0018 and returned all five synthetic accounts |
| Original copied data / integrity / foreign keys | All original rows unchanged; integrity OK; zero violations |
| Ruff for changed Python / Git whitespace | Passed |

The rollback execution used base commit
`6cca96ec1ff596c1d0dbef4a601f2e848c6b9e6b`; the actual deployed rollback commit
still needs operator attribution. The disposable PostgreSQL cluster was stopped.

A development hot-reload/chunk parse failure occurred while compiling a separate
production build. Final functional/layout checks were repeated against a freshly
packaged standalone server and fresh browser context; no runtime errors remained.
Development CSS preload warnings and the existing Starlette/httpx test deprecation
are not production-browser failures. Full-page screenshots can distort fixed
navigation; final viewport screenshots were used to verify the real navigation.

## Evidence and changed files

### Reopen the retained isolated review

These commands reuse the tested copy and packaged local-auth review build in this
workspace. They do not run a migration or start a hosted service. From repository
root, in the API terminal:

```powershell
$env:DATABASE_URL = 'sqlite:///D:/PythonProjects/JournalMe/backups/jm-al02/review.sqlite3'
$env:JOURNALME_DATA_PROVIDER = 'local'
$env:JOURNALME_STORAGE_PROVIDER = 'local'
$env:JOURNALME_STORAGE_PATH = 'D:/PythonProjects/JournalMe/backups/jm-al02/storage'
$env:JOURNALME_LOCAL_USER_EMAIL = 'jm-al02@journalme.local'
$env:JOURNALME_AUTO_MIGRATE = 'false'
$env:JOURNALME_BOOTSTRAP_LOCAL_DATA = 'false'
$env:JOURNALME_API_PORT = '8067'
$env:JOURNALME_CORS_ORIGINS = 'http://127.0.0.1:3071,http://localhost:3071'
.\start_journalme_backend.ps1
```

In a second terminal at repository root:

```powershell
$env:PORT = '3071'
$env:HOSTNAME = '127.0.0.1'
node .\frontend\.next-jm-al02-final-build\standalone\server.js
```

Open `http://127.0.0.1:3071/accounts`. The five synthetic accounts and completed
journey remain available. The API origin is baked into this review artifact.
Never publish it or point its local-auth backend at a production database.

### Reports, screenshots and file inventory

Private/generated evidence (ignored, local):

- `backups/jm-al02/review.report.json` — migration-copy preservation rehearsal.
- `backups/jm-al02/promotion-preservation.json` — unchanged account/trade/broker
  rows immediately across the browser promotion.
- `backups/jm-al02/delayed-upload-check.json` — per-account delayed/replay checks.
- `backups/jm-al02/validation-report.json` — final fixture/data/earnings/test counts.
- `backups/jm-al02/backend-tests.xml`, `frontend-tests.xml` — complete suite reports.
- `backups/jm-al02/final-broker-checks.xml` — final focused broker compatibility check.
- `backups/jm-al02/rollback-verified/backend/` — reviewed local rollback rehearsal.
- `output/playwright/jm-al02/final-runtime-results.txt` — final standalone checks.
- `output/playwright/jm-al02/17-final-payout-mobile.png` — readable mobile receipt.
- `output/playwright/jm-al02/18-final-accounts-mobile.png` and
  `19-final-accounts-desktop.png` — final viewport layout captures.
- `output/playwright/jm-al02/` also retains snapshots, before/fixed screenshots
  and CLI interaction scripts. These are synthetic test artifacts, not production
  screenshots or a deployed test scheduler.

JM-AL02 source/documentation changes relative to AL01:

- `frontend/src/components/preset-wizard.tsx`
- `frontend/src/components/preset-wizard.test.tsx` (new)
- `frontend/src/components/account-journey.tsx`
- `frontend/src/components/account-journey.test.tsx`
- `frontend/src/app/accounts/page.tsx`
- `frontend/src/app/accounts/[id]/page.tsx`
- `frontend/src/app/accounts/[id]/page.test.tsx` (new)
- `frontend/src/app/globals.css`
- `frontend/src/lib/api.ts` (existing unrelated API configuration retained)
- `frontend/src/lib/api.test.ts`
- `backend/tools/assemble_rollback_release.py`
- `backend/tests/test_rollback_release.py` (new)
- `docs/ACCOUNT_LIFECYCLE_RELEASE.md` (new)
- `docs/ACCOUNT_LIFECYCLE.md`
- `docs/PRODUCTION_RELEASE_OPERATIONS.md` (existing unrelated notes retained)
- `docs/recovery/JM-AL02_CHECKPOINT.md` (this file)

JM-AL02 adds **no database migration**. Do not deploy the loopback/local-auth
validation build. Hosted backups/restores, production image/provider configuration,
real AddOn/PC synchronization, native iOS/Safari, packaged Electron installer and
actual production deployment were not exercised. These limits are explicit release
gates, not implied approvals or claims of verified production readiness.
