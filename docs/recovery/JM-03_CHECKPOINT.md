# JM-03 financial integrity and connected trading intelligence

Source candidate for JournalMe, WaveRR and WaveRR Lab. Validation used isolated fixtures and temporary build outputs. A read-only query of JournalMe's local backend SQLite found revision 0018, three accounts and 98 included trades. The database contained neither the reported broker cash of $51,513 nor the imported balance of $52,198. The hosted deployment, production account mapping and provenance of the reported balance discrepancies remain unverified.

## Accounting

- The shared balance resolver separates broker cash, broker net liquidation (equity), imported report balances and the canonical trading ledger. Only cash can supply the broker balance headline. The observation must be fresh and at least as recent as the known ledger activity to override a newer calculation. Home and Accounts show the source and timestamp.
- Financial roll-forward uses the closing fill's trading date where present, with the account's session rollover as fallback. Session and review attribution still use the opening date. A report cutoff through a position can split booked P&L or commissions. The resolver holds that report balance when the split is unknown, or when later included trades have pending fees or disputed boundaries.
- A replay can fill a previously unknown commission after matching the existing execution identity and economics. The ledger recalculates fees once the same flat-to-flat round trip has all its fees. Allocations continue to share a reversal fill across both sides. Conflicting fees remain subject to reconciliation. Fee completion alone does not establish historical execution coverage.
- Fees, prop cycle P&L and payout receipts continue to use their existing lifecycle definitions. The payout-approval versus imported-withdrawal overlap still needs transaction-level evidence and a dedicated correction to avoid blanket suppression of independent withdrawals. No account was remapped and no balancing adjustment was created.

## NinjaTrader and Companion

- Source-level writes serialize in PostgreSQL. Repeated execution batch starts retain expected IDs, and duplicate completion returns the last durable receipt. Balance observations cannot regress when older uploads arrive late. Settings show last fill sync, last balance observation, completed replay scope and known missing batch executions independently of connection status.
- The AddOn performs HTTP delivery outside the live-fill queue's file lock. It removes acknowledged records from the latest queue contents and preserves fills appended during requests. Retry delays are bounded per source. The file queue survives restarts. Client backoff counters and the pending replay completion handle remain in memory. The API retains the batch scope, and the AddOn can obtain current-session evidence again on reconnect.
- Match scoring distinguishes a physical contract from a continuous root, holds rollover ambiguities for review, excludes superseded trades and keeps confirmed links. Phase timestamps constrain pre-entry and post-trade candidates. Suggestions do not establish an episode's confirmed trade. Matching and unmatching preserve legacy image attachments.
- Authenticated images load near the viewport, time out and offer a retry from the image view. Requests stay on the configured JournalMe origin. Companion uses a stable submission ID for retries of an unchanged draft while the panel is open. The API returns the original moment and image if the submission already succeeded.

Historical archives and promotion links still use the existing lifecycle workflow, with each stage retaining its own balance and trades. The intelligence page displays account stage and outcome separately from archive visibility. It excludes outcomes that had not closed when the next trade began, adds a consecutive-loss comparison and links comparison groups to example trades. The findings are descriptive associations.

## Research Pack synchronization

The existing account-owned v3 ZIP export remains the portable contract. Opt-in requests use `GET /api/v1/exports/waverr-research.zip?account_id=<UUID>&sync=true`. A matching `If-None-Match` revision returns HTTP 304 before storage reads or ZIP compression. The revision includes model evidence and immutable storage references. An incomplete media export has no revision header so the runner rechecks it. A changed account receives a full v3 snapshot.

The local pull runner calls the existing authenticated, loopback WaveRR importer with `sync=true`. It verifies the WaveRR health response before attaching the research credential, checks the producer's account ID, and saves its SQLite checkpoint only after WaveRR acknowledges the snapshot. Selected accounts can be active or archived. A failed account retains its previous revision while other selected accounts continue. Each transfer is capped at 64 MiB, automatic Core archives are capped at 512 MiB, and duplicate automatic imports do not create duplicate ZIP archives. Newer source snapshots can correct or restore previous values under stable source IDs. The importer retains prior source versions and rejects automatic snapshots older than the account's acknowledged producer timestamp.

Changed snapshots can resend unchanged media. Row-level transport, screenshot transfer by content reference, source delete tombstones and a web Settings status view are outstanding. Keep using the manual pack for a portable handoff. The pull runner supplies its own status command. Hosted polling requires an existing valid owner access token and a launcher capable of supplying fresh tokens after expiry. No new authentication mechanism or provider access was introduced.

## Replay and research evidence

WaveRR keeps human evidence in its JournalMe research store and aligns it with physical-contract market bars available by the replay cutoff. Lab keeps blind conversations, notes, drawings, screenshots and execution outcome fields behind their evidence cutoffs. Decision-time observations must have both capture and availability timestamps within the cutoff. Post-trade replay explicitly reveals up to 30 further minutes. Excursions measure the available full in-trade minutes against the recorded average entry in points, with actual minute coverage shown. A missing or mismatched physical contract does not supply executable prices.

Lab keeps original evidence separate from replay observations and supervised Codex output. Later-recorded notes retain their research cutoff and source archive. The patch adds no automatic inference. Independent WaveRR shadow decisions, formal thesis scoring, controlled counterfactuals and statistical uncertainty for JournalMe behavioral comparisons remain outstanding.

## Local activation

Run the existing backend launchers in separate owner shells after reviewing their selected private environments. JournalMe remains on migration 0018 and the existing launcher checks schema compatibility before serving. WaveRR Core creates its additive automatic-import tables when it opens the existing research store. Use the existing recovery procedure for persistent stores before activating new builds. Production release still requires the previously agreed restore, runtime-role and release approvals. [JournalMe production operations](../PRODUCTION_RELEASE_OPERATIONS.md)

```powershell
& 'D:\PythonProjects\JournalMe\start_journalme_backend.ps1'
& 'D:\PythonProjects\Waverr\start_waverr_backend.ps1'
```

In a separate local shell, supply the existing `WAVERR_JOURNALME_RESEARCH_TOKEN` through the same private environment used by Core. Hosted JournalMe also requires `JOURNALME_SYNC_ACCESS_TOKEN` and the approved HTTPS API base through `--journalme`. Select each account using the UUID from its account URL. The default invocation performs one pass. Append `--watch` for automatic polling, with exponential backoff capped at five minutes. Choose a checkpoint location under a private, already-created local directory.

```powershell
Set-Location -LiteralPath 'D:\PythonProjects\JournalMe'
$checkpoint = 'D:\PythonProjects\Waverr\.runtime\journalme-sync.sqlite3'
.\.venv\Scripts\python.exe backend\tools\sync_waverr_research.py --state $checkpoint --account <account-uuid>
.\.venv\Scripts\python.exe backend\tools\sync_waverr_research.py --state $checkpoint --status
```

For local JournalMe web, run `npm.cmd run dev` under `JournalMe\frontend`. For local Lab, use the existing `start_waverr_lab.ps1` with the currently selected private profile. Updating the AddOn and Companion requires their existing owner-controlled installation paths. [NinjaTrader rollout](../NINJATRADER_BRIDGE_ROLLOUT.md)

If WaveRR is offline, the runner keeps its acknowledged state and JournalMe continues. If JournalMe is offline, WaveRR research continues. After restoring a Core store that predates the local pull checkpoint, start with a new checkpoint file to reoffer the selected accounts through the idempotent importer.

## Validation and outstanding release gates

- 67 JournalMe backend fixtures passed, covering balance reconciliation, bridge retry and delayed fees, cross-source imports, lifecycle, captures, ownership and Research Pack synchronization.
- 14 JournalMe frontend tests passed. Next.js production build and isolated desktop shell compilation passed.
- 27 WaveRR pack, pattern and market alignment tests passed. The correction test also passed after adding the restore-to-earlier-value case.
- A synthetic cross-repository run connected the real JournalMe exporter, pull runner and Core importer in process. It backfilled active and archived accounts, skipped unchanged polls, applied a correction to one account and released the temporary SQLite stores.
- Six Lab replay/observation tests passed. Renderer and Electron type checks and isolated builds passed.
- The bridge compiled against installed NinjaTrader assemblies. The Companion script passed `node --check`.

The local read-only database check was the only real-data verification. Hosted account discrepancies, live NinjaTrader catch-up, PostgreSQL concurrency, real Chrome storage/auth, unattended hosted credentials, live multi-application transport and Windows installer acceptance remain release gates. No production data, services, archives or broker permissions were modified.
