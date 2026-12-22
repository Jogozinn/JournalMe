# JM-03A synchronization release checkpoint and activation

JM-03A is a source release candidate. The hosted baseline is JM-03 at commit 59af8c4. Northflank and Vercel deploy from GitHub, so pushing the production branch remains an owner-controlled production action.

## Verified queue disposition

The installed AddOn source matches JM-03 version 0.9.0. The local v2 queue contains two execution records from the same former installation. Their v2 record identities match the payload identities. The former installation is removed, so the current AddOn skips these records before HTTP delivery. The historical 409 responses cannot be attributed to them.

A read-only Supabase transaction verified both execution IDs were already materialized under the current installation. Execution economics, ownership and mapped accounts matched. The receipts contain no commissions. Both raw queue records remain in active local storage while NinjaTrader is running. A private byte-for-byte recovery copy was created and verified. Bridge 0.9.1 will transfer the old-installation records into local reconciliation storage without posting them under the new installation.

## Bridge 0.9.1

- The existing v2 queue stays readable. Delivery clears a record after an execution acknowledgment or a durable local transfer for review. Malformed records, identity mismatches, unknown installations and permanent execution conflicts retain their exact encoded evidence. The initial queue snapshot and existing recovery copies are preserved.
- Transport failures persist retry eligibility by record with a timestamp and bounded backoff. HTTP 429 uses the server retry header when available. A failing record does not block unrelated eligible records. Replay receipts survive restart and incomplete receipts keep their original scope.
- Server discovery refreshes authorization before new capture, replay and balance activity. Actual connected broker accounts supply balance observations. Authorized accounts get periodic observations even when balances are unchanged. Authorization revocation stops live submissions and the API remains authoritative on every write. Pending accounts, including simulation accounts, remain discoverable.
- Broker Connections reports installation heartbeat, attempted delivery, pending records, records awaiting local review, fill sync, balance observation and replay coverage separately. Existing 0.9.0 clients can continue to use the same v2 protocol during a staged rollout.

## Research transport and lifecycle

JournalMe issues one owner-authorized WaveRR grant scoped to selected active or archived account IDs. This credential is valid only for the research lease and account-owned pack routes. The server stores a hash. The runner stores the secret in Windows user DPAPI, bound to the configured API URL. Open leases renew automatically inside a 30-day idle window. The 180-day rotation date requires a new owner-issued credential. Rotation and revocation invalidate the previous credential.

The WaveRR launcher can supervise the existing pull runner. Each account retains its checkpoint independently. An unchanged revision returns HTTP 304. Changed scoped snapshots omit verified cached media from the hosted response. The runner reassembles the complete v3 ZIP for the existing local importer, with a 64 MiB cache and existing transfer and archive caps. The bounded local cache may fetch evicted media again. Changed snapshots still use full v3 row metadata and can store another full archive in Core.

An explicitly complete, timestamped account snapshot can withdraw a missing research case from the current Lab and learning lists. Its archive, identity, prior versions and conversation remain available. Scope revocation stops future reads and preserves previously commissioned research. The portable manual ZIP continues to serve as a fallback.

My Trades can filter on the stable WaveRR account identity and labels archived accounts. The existing replay cutoff and market contract requirements continue to protect blind review and prevent price substitution. The worker performs deterministic ingestion only.

## Activation

1. Complete the backup and isolated-restore gates below. Review the selective release contents. Deploy JournalMe API and frontend through the approved workflow, then launch the matching WaveRR Core and Lab source. JournalMe remains at revision 0018. Core adds its account-label and withdrawal-history tables to the existing SQLite research store on open.
2. In JournalMe, open **Settings → Data & backups → Automatic WaveRR research sync**, choose the accounts, and issue the credential. Run the one-time setup below under the same Windows user that runs WaveRR. Substitute the approved hosted API base, including its API prefix.

```powershell
Set-Location -LiteralPath 'D:\PythonProjects\JournalMe'
$api = 'https://<approved-api-origin>/api/v1'
$runtime = 'D:\PythonProjects\Waverr\.runtime'
$state = Join-Path $runtime 'journalme-sync.sqlite3'
$grant = Join-Path $runtime 'journalme-research.dpapi'
.\.venv\Scripts\python.exe backend\tools\sync_waverr_research.py --journalme $api --state $state --credential-file $grant --store-credential
```

3. With the existing WaveRR research token available to its normal launcher, start the existing Core supervisor and poll status. Use PowerShell 7 for the opt-in worker launcher. The CLI status call is read-only.

```powershell
& 'D:\PythonProjects\Waverr\start_waverr_backend.ps1' -JournalMeApi $api
# From a separate shell, only when checking status
& 'D:\PythonProjects\JournalMe\.venv\Scripts\python.exe' 'D:\PythonProjects\JournalMe\backend\tools\sync_waverr_research.py' --state 'D:\PythonProjects\Waverr\.runtime\journalme-sync.sqlite3' --status
```

4. When the owner can restart NinjaTrader normally, install and compile the [0.9.1 AddOn source](../../integrations/ninjatrader/JournalMeBridge.cs) via the existing AddOn procedure. Keep the current configuration and account mappings. Verify the startup version and run the [sanitized queue review](../../integrations/ninjatrader/review_bridge_queue.ps1). Once the old records appear in local reconciliation, compare against the documented hosted receipts. The two records require no upload or commission repair on the evidence available.

```powershell
& 'D:\PythonProjects\JournalMe\integrations\ninjatrader\review_bridge_queue.ps1'
```

Companion stays on the existing release. JM-03A changes no extension source or public Companion package.

## Backup and restore gates

For the release checkpoint, use a new child directory on an existing private encrypted volume for the database and Storage exports. The standard backup utility takes a read-only repeatable-read snapshot, exports roles without passwords, records archive and object hashes, and verifies an isolated restore. Retain the previous verified backup until the new copy passes both verification and restore. Keep backup roots and the existing private environment outside release contents. The commands below are owner operations and have not been run against production.

```powershell
Set-Location -LiteralPath 'D:\PythonProjects\JournalMe\backend'
$python = 'D:\PythonProjects\JournalMe\.venv\Scripts\python.exe'
$backup = '<new private path on the encrypted volume>'
New-Item -ItemType Directory -Path $backup -ErrorAction Stop | Out-Null
$database = Join-Path $backup 'database'
$objects = Join-Path $backup 'storage'
& $python -m dotenv -f '..\.env' run --no-override -- $python -m app.backup backup-db --output-dir $database
if ($LASTEXITCODE) { throw 'Database backup failed.' }
& $python -m app.backup verify-db --dump "$database\database.dump" --report "$database\database-report.json"
if ($LASTEXITCODE) { throw 'Database verification failed.' }
& $python -m dotenv -f '..\.env' run --no-override -- $python -m app.backup export-storage --output-dir $objects
if ($LASTEXITCODE) { throw 'Private Storage export failed.' }
& $python -m app.backup verify-storage --directory $objects
if ($LASTEXITCODE) { throw 'Private Storage verification failed.' }
```

In a separate restore environment, supply the existing private variables for a new empty loopback PostgreSQL target and a disposable loopback Supabase Storage target. Use the password-free role artifact with the existing operator procedure. Run the guarded restore tools and compare schema, role, ownership, data and object references. The operator handoff lists the full isolated-role and Storage checks. [Production recovery operations](../PRODUCTION_RELEASE_OPERATIONS.md)

```powershell
& $python -m app.backup restore-db --dump "$database\database.dump" --report "$database\database-report.json"
& $python -m app.backup restore-storage --directory $objects
& $python -m app.backup reconcile-storage --directory $objects --restored-database
```

The existing local `encrypted_pg_backup.py` supports `--expected-revision 0018` for a Windows DPAPI-wrapped, authenticated encrypted PostgreSQL archive. It streams and verifies the archive without writing a plaintext dump. This is an additional database-only format. Use the standard recovery bundle above when rehearsing the complete database, role and private Storage restore.

## Selective release contents

- **JournalMe** includes the changed bridge and queue review sources under `integrations/ninjatrader`, research grant service and tests, Research Pack API and runner, bridge API and schemas, connection and data settings, and this checkpoint. Keep the existing local encrypted backup utility, environment files, production repair scripts, generated folders, private PostgreSQL/Storage outputs and queue copies out of staging.
- **WaveRR** includes the targeted `backend/main.py` research API hunks, `journalme_pattern_intelligence.py`, its research test, and `start_waverr_backend.ps1`. Review and stage only JM-03A hunks where the worktree contains other edits.
- **Lab** includes the My Trades account filter and selection refresh in `src/components/JournalMeTradeViews.tsx` and `src/App.tsx`.

Review each checkout with `git diff -- <specific paths>` before staging or packaging. No push, release publication or service cutover is part of this checkpoint.

## Validation

- Read-only hosted Supabase verification confirmed revision 0018 and two matching materialized receipts. The local queue remained at two records and its original copy matched byte-for-byte.
- 34 JournalMe backend, 28 WaveRR backend, five JournalMe frontend and six Lab replay fixtures passed. JournalMe frontend and Lab renderer/Electron builds passed. Bridge 0.9.1 compiled against the installed NinjaTrader assemblies.
- The synthetic cross-repository run passed with the actual exporter and Core importer, Windows DPAPI, active and archived backfill, unchanged polls, correction with omitted hosted media, original screenshot retrieval, case withdrawal and grant revocation.

Pending production acceptance includes the owner-controlled AddOn install and queue transfer, hosted credential creation, an initial hosted account backfill through the new runner, and the encrypted backup plus isolated restore drill. The installed JM-03 AddOn and the hosted database and Storage were left running.
