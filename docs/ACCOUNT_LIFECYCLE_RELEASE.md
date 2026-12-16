# JM-AL02 — account lifecycle release procedure

Status: locally validated release candidate. **Production execution is not
authorized.** These instructions prepare the operator's later approved release.
The reviewed schema transition is **0017 → 0018**; JM-AL02 adds no migration.
Functional evidence and limitations: [checkpoint](recovery/JM-AL02_CHECKPOINT.md).

## Required release gates

Record the actual API/frontend deployment providers, image/build identifiers,
approved API/browser origins, database project and backend database role. These
cannot be inferred from local ports or a successful generic `/health` response.
The deployed application revision and hosting rollback mechanism have not been
attributed by this local validation.

Create a reviewed release commit/archive containing the intended JM-AL01/AL02
files and required existing configuration. The shared checkout contains unrelated
uncommitted work and new untracked feature files: deploying current Git HEAD alone
would omit the implementation. Do not automatically stage or publish everything.
Retain a manifest/digest of the reviewed release and exact previous working build.

Before production approval, require:

1. Provider-native restorable database snapshot plus verified logical archive and
   private Storage object backup.
2. An isolated restore with database/Auth/RLS/Storage reconciliation, followed by
   0017 → 0018 migration and the same backend role/auth configuration as production.
3. A tested previous-application rollback artifact that recognizes head 0018.
4. Reviewed public frontend build settings and backend secret/runtime settings.
5. An owner-approved maintenance window, rollback operator and recovery window.

The local PostgreSQL tests and SQLite copy rehearsal satisfy development
validation. They do not substitute for the production restore and hosted-role gates.

## Read-only preflight

Run from the release's `backend/` directory with credentials supplied by the
existing secret manager/environment. Do not put URLs containing credentials,
tokens or bridge keys in commands, tickets or screenshots.

```powershell
python -m app.migrations revision
python -m app.backup inspect-db
```

Expect installed revision **0017** and supported head **0018**. Stop for any other
revision; investigate it rather than stamping/resetting a database. The new API's
`migrations check` intentionally fails until the reviewed upgrade is applied.
Confirm database identity using the approved provider record and private backup
report. Do not use root `journalme.db` (0006) as a substitute for the backend DB.

Record row counts and representative IDs/account ownership for trading accounts,
trades, fills, orders, broker connections/events, balances, imports, journals,
payouts and attachments. Record actual installation/source IDs and mapped account
IDs privately. Check queue counts on the NinjaTrader PC without opening keys or
upload payloads. Do not reinterpret heartbeat freshness as execution completeness.

## Backup and isolated restore

Use a new **private encrypted destination**. Configure the intended Supabase
database and private Storage through the established environment settings. The
following commands are future approved operations, not operations performed by
JM-AL02 against production:

```powershell
python -m app.backup backup-db --output-dir <private-backup-root>/database
python -m app.backup verify-db `
  --dump <private-backup-root>/database/database.dump `
  --report <private-backup-root>/database/database-report.json
python -m app.backup export-storage --output-dir <private-backup-root>/storage
python -m app.backup verify-storage --directory <private-backup-root>/storage
```

Also record the provider-native snapshot ID and demonstrate its restore path.
Failure to read a schema or object is a failed backup gate, not permission to use
a partial archive. Preserve Auth rows, policies, role definitions, extension
requirements and object bytes; the in-app ZIP is not a complete disaster backup.

Restore into a new empty isolated Supabase-compatible environment. The existing
CLI deliberately restricts automated database restore to loopback:

```powershell
$env:JOURNALME_RESTORE_DATABASE_URL = '<empty loopback restore target from secret manager>'
python -m app.backup restore-db `
  --dump <private-backup-root>/database/database.dump `
  --report <private-backup-root>/database/database-report.json
```

For isolated Storage recovery, point Storage settings at the disposable local
Supabase instance and a private bucket, then run:

```powershell
python -m app.backup restore-storage --directory <private-backup-root>/storage
python -m app.backup reconcile-storage `
  --directory <private-backup-root>/storage --restored-database
```

Verify original row identities/counts, ownership, source mappings, payout states,
attachments and object hashes. Apply/test 0018 on this restored environment before
requesting production execution. Do not relax the restore tool's target guards.

## Build and configuration

Backend startup settings:

```text
JOURNALME_DATA_PROVIDER=supabase
JOURNALME_STORAGE_PROVIDER=supabase
JOURNALME_AUTO_MIGRATE=false
JOURNALME_BOOTSTRAP_LOCAL_DATA=false
JOURNALME_CORS_ORIGINS=<approved HTTPS frontend origins>
```

Supply `SUPABASE_DB_URL`, Supabase Auth/Storage settings and server credentials via
the existing secret mechanism. Keep secrets out of frontend build variables.
Use the existing startup entry point or an explicitly configured server command:

```powershell
python -m uvicorn app.main:app --host 0.0.0.0 --port 8066
```

Confirm the actual deployment port rather than changing it from a local example.
The migration job must use the reviewed direct database connection.

Frontend public settings must be present **before** `npm.cmd run build`:

```text
NEXT_PUBLIC_JOURNALME_API_URL=<approved HTTPS API origin>/api/v1
NEXT_PUBLIC_AUTH_MODE=hosted
NEXT_PUBLIC_SUPABASE_URL=<approved Supabase project URL>
NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY=<project publishable key>
```

The existing `NEXT_PUBLIC_SUPABASE_ANON_KEY` fallback is also supported. Never
provide the service-role key to a browser build. Runtime environment changes
cannot repair an already baked `NEXT_PUBLIC_*` value. The current frontend Docker
recipe has no public build-argument declarations; do not assume runtime Compose
variables or arbitrary `--build-arg` flags configure a hosted image. Confirm the
actual hosting build's environment injection before release. Container image
build/deployment was not available in this validation.

The AL02 validation build is deliberately **local-auth / loopback API**. Do not
deploy it. Rebuild an approved release with the real hosted public configuration.
For standalone Next.js hosting, package the generated standalone server, `public/`
and matching `.next/static/` assets together. Test the actual packaged artifact,
not just the compiler result. Local standalone browser validation passed.

## Approved migration and deployment sequence

1. Obtain explicit production approval after the gates above. Keep account and
   rule edits paused during the migration/verification window. Retain the existing
   AddOn configuration, keys and source mappings; do not reinstall/rotate them for
   a lifecycle release. If the API is briefly unavailable, preserve its existing
   durable retry queues. Do not clear them or reset cursors.
2. Recheck target revision 0017 and the reviewed release head. Apply once:

   ```powershell
   python -m app.migrations upgrade
   python -m app.migrations check
   ```

3. Confirm revision 0018. The additive migration creates `account_promotions` and
   nullable lifecycle/receipt columns. Before user edits, new promotion rows should
   be zero and the added metadata should remain null. Compare original IDs/values
   and counts against the preflight evidence; the migration does not reassign or
   rewrite any ledger or broker row.
4. Verify PostgreSQL protection with a read-only query:

   ```sql
   SELECT relrowsecurity FROM pg_class
   WHERE oid = 'public.account_promotions'::regclass;
   SELECT policyname FROM pg_policies
   WHERE schemaname = 'public' AND tablename = 'account_promotions';
   ```

   Expect RLS enabled and no browser client policy. Verify the existing privileged
   backend role can access the table while anon/authenticated browser database
   roles cannot bypass the API. The migration already enables RLS; applying the
   entire policy script is not a required lifecycle cutover step. Never disable
   RLS to work around a backend-role mismatch.
5. Deploy the matching API with automatic migration/bootstrap disabled. Verify
   product health, read-only schema check, authenticated account access and
   cross-user denial. Deploy the matching frontend with reviewed baked origins
   and hosted authentication. Verify through the actual deployed browser origin.
6. Observe existing account source synchronization with the same keys/identity.
   Check queue counts, duplicates, pending-source denial and original account
   assignment. No live trade is needed solely for release verification.

## Browser and integration verification

Use an owned disposable account pair in the restored environment first. In
production, establish a real promotion only after its account identities and date
are explicitly confirmed by the owner.

- Register a funded account once through Accounts, or select its existing record.
  Review/authorize the detected NinjaTrader source separately. Its source account
  stays distinct from the evaluation source.
- Evaluation fixture: start December 1, promotion December 3, two execution-bearing
  dates and $1,500 profit. Expect two elapsed days to pass, one pass and one funded
  account earned. Evaluation profit must not become received cash earnings.
- Confirm promotion and compare account count, trade IDs, raw execution IDs,
  source mappings, balances and drawdowns before/after. Test delayed uploads only
  in simulation/restored data; original source identity must remain authoritative.
- Switch selectors between evaluation, funded, live and ordinary accounts.
  Confirm historical analytics are independent and remain available after pass.
- Correct a link with a required reason and select another registered successor.
  Check audit history and confirm no trades, payouts or broker mappings move.
- Record known fees; leave unknown amounts blank. Approval estimates must not count
  as received payouts. Explicit actual amount/date receipt confirmation must update
  journey earnings immediately. A payout/adjustment balance change must refresh the
  selector without page reload.
- Verify account creation retry does not create another account after a profile
  save failure. Confirm live stage on both wizard selection and review.
- Review desktop and phone widths, including 320 pixels. Tables may scroll inside
  their containers; page content and receipt controls must not overflow.
- Check archive/restore, groups, existing account records and Waverr v3 exports.
  Pending broker sources remain unauthorized. No autonomous trading is enabled.

The AL02 financial fixtures used $100 evaluation fee, $50 funded activation fee,
zero live activation fee and a $400 actual receipt: expected actual net $250.
These are synthetic validation values, not a claim about the owner's real costs.

## Rollback

Keep schema **0018** installed. Do not run its downgrade after lifecycle data is
recorded, reset balances, move executions or restore a stale database over newer
fills. API/application rollback is the first response to an application failure.

Assemble from the **actual previously deployed working commit**, not an assumed
local HEAD, into a new private build directory:

```powershell
python backend/tools/assemble_rollback_release.py `
  --base-ref <previous-working-commit> --output-dir <new-rollback-directory>
```

The assembler now includes the gate's `local-services.json` and current migration
graph/head. Verify the resulting artifact using its own working directory and
explicit restored database environment:

```powershell
python -m app.migrations check
python -m uvicorn app.main:app --host 0.0.0.0 --port 8066
```

Override an old container's startup command if it binds a different historical
port. Deploy the matched previous frontend/API only after artifact testing. The
old UI will not manage lifecycle metadata: keep lifecycle/account-type edits frozen
until the feature release returns. Retain promotion/fee/receipt rows untouched and
keep original broker keys, mappings and retry queues. Reconcile delayed uploads
through the established ingestion path, not by replaying them into successors.

Local proof used base commit `6cca96ec1ff596c1d0dbef4a601f2e848c6b9e6b` plus the
current startup gate/graph and verified startup/account reads on isolated 0018.
That does not establish this commit as the actual deployed rollback version.

Database restore is a separately authorized disaster-recovery operation. Restore
to a new isolated target first, preserve post-backup events and Storage, reconcile
the recovery window and queued uploads, and obtain explicit approval for cutover.
Do not automatically overwrite a live database as part of this release rollback.
