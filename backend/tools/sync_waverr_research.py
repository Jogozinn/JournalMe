"""Pull selected JournalMe Research Packs into an existing local WaveRR instance."""
from __future__ import annotations

import argparse
import io
import json
import os
import sqlite3
import time
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx

MAX_PACK_BYTES = 64 * 1024 * 1024
LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def endpoint(value: str, *, local: bool) -> str:
    parsed = urlsplit(value)
    allowed = parsed.scheme == "https" or (
        parsed.scheme == "http" and parsed.hostname in LOOPBACK
    )
    if (not allowed or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or (local and (parsed.hostname not in LOOPBACK or parsed.path not in {"", "/"}))):
        raise ValueError("Use HTTPS for a hosted JournalMe API and a loopback URL for WaveRR.")
    return value.rstrip("/")


def sync_account(
    client: httpx.Client,
    *,
    journalme: str,
    waverr: str,
    account: UUID,
    export_token: str | None,
    research_token: str,
    etag: str | None,
) -> dict:
    headers = {"Authorization": f"Bearer {export_token}"} if export_token else {}
    if etag:
        headers["If-None-Match"] = etag
    with client.stream(
        "GET", f"{journalme}/exports/waverr-research.zip",
        params={"account_id": str(account), "sync": "true"}, headers=headers,
    ) as response:
        if response.status_code == 304 and etag:
            return {"etag": etag, "status": "UNCHANGED"}
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected JournalMe export response.")
        payload = io.BytesIO()
        for chunk in response.iter_bytes(chunk_size=64 * 1024):
            if payload.tell() + len(chunk) > MAX_PACK_BYTES:
                raise ValueError("Pack exceeds the 64 MiB transfer limit.")
            payload.write(chunk)
        new_etag = response.headers.get("ETag")
    with zipfile.ZipFile(payload) as archive:
        if archive.getinfo("manifest.json").file_size > 1024 * 1024:
            raise ValueError("Research pack manifest exceeds the transfer limit.")
        manifest = json.loads(archive.read("manifest.json"))
    if (manifest.get("product") != "JournalMe"
            or manifest.get("export_type") != "waverr_research_pack"
            or manifest.get("schema_version") != 3
            or (manifest.get("account") or {}).get("id") != str(account)):
        raise ValueError("JournalMe returned a pack outside the selected account or contract.")

    response = client.post(
        f"{waverr}/research/journalme/import",
        params={"filename": f"journalme-sync-{account}.zip", "sync": "true"},
        headers={"Authorization": f"Bearer {research_token}", "Content-Type": "application/zip"},
        content=payload.getvalue(),
    )
    response.raise_for_status()
    result = response.json()
    if result.get("status") not in {"IMPORTED", "REPROCESSED", "DUPLICATE"}:
        raise ValueError("WaveRR did not acknowledge the pack.")
    return {
        "etag": new_etag,
        "status": result["status"],
        "logical_dataset_sha256": result.get("logical_dataset_sha256"),
        "coverage": manifest.get("dataset_counts"),
        "eligible_trades": result.get("eligible_trades"),
        "quarantined_trades": result.get("quarantined_trades"),
    }


def run_cycle(args: argparse.Namespace, client: httpx.Client, state: sqlite3.Connection) -> bool:
    # Verify product identity before sending the read-only research credential.
    health = client.get(f"{args.waverr}/health")
    health.raise_for_status()
    if health.json().get("product") != "WaveRR":
        raise ValueError("The local research endpoint is not WaveRR.")

    all_succeeded = True
    for account in args.account:
        key = (args.journalme, args.waverr, str(account))
        # Serialize workers sharing one checkpoint. Failure leaves the previous
        # acknowledged revision available for retry.
        state.execute("BEGIN IMMEDIATE")
        with state:
            row = state.execute(
                "SELECT result FROM checkpoints WHERE journalme=? AND waverr=? AND account_id=?",
                key,
            ).fetchone()
            previous = json.loads(row[0]) if row else {}
            try:
                result = sync_account(
                    client, journalme=args.journalme, waverr=args.waverr, account=account,
                    export_token=os.getenv("JOURNALME_SYNC_ACCESS_TOKEN"),
                    research_token=args.research_token, etag=previous.get("etag"),
                )
            except (httpx.HTTPError, ValueError, KeyError, zipfile.BadZipFile) as exc:
                all_succeeded = False
                error = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                print(f"{account}: {error}", flush=True)
                result = {**previous, "last_error": error}
            else:
                result = {**previous, **result, "last_error": None,
                          "last_success_utc": datetime.now(timezone.utc).isoformat()}
                print(f"{account}: {result['status']}", flush=True)
            state.execute(
                "INSERT INTO checkpoints VALUES(?,?,?,?) ON CONFLICT DO UPDATE SET result=excluded.result",
                (*key, json.dumps(result)),
            )
    return all_succeeded


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journalme", default="http://127.0.0.1:8066/api/v1")
    parser.add_argument("--waverr", default="http://127.0.0.1:8010")
    parser.add_argument("--account", action="append", type=UUID, default=[])
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()
    if args.status:
        if not args.state.is_file():
            parser.error("No checkpoint has been written.")
        with closing(sqlite3.connect(args.state.resolve().as_uri() + "?mode=ro", uri=True)) as state:
            for account, result in state.execute("SELECT account_id, result FROM checkpoints ORDER BY account_id"):
                print(json.dumps({"account_id": account, **json.loads(result)}))
        return 0
    args.research_token = os.getenv("WAVERR_JOURNALME_RESEARCH_TOKEN")
    args.account = list(dict.fromkeys(args.account))
    if not 1 <= len(args.account) <= 32 or not args.research_token:
        parser.error("Select 1–32 accounts and set WAVERR_JOURNALME_RESEARCH_TOKEN.")
    try:
        args.journalme = endpoint(args.journalme, local=False)
        args.waverr = endpoint(args.waverr, local=True)
    except ValueError as exc:
        parser.error(str(exc))
    if urlsplit(args.journalme).hostname not in LOOPBACK and not os.getenv("JOURNALME_SYNC_ACCESS_TOKEN"):
        parser.error("Hosted JournalMe requires a current JOURNALME_SYNC_ACCESS_TOKEN.")

    with closing(sqlite3.connect(args.state, timeout=5)) as state, httpx.Client(
        timeout=60, trust_env=False, follow_redirects=False
    ) as client:
        state.execute(
            "CREATE TABLE IF NOT EXISTS checkpoints (journalme TEXT, waverr TEXT, account_id TEXT, "
            "result TEXT NOT NULL, PRIMARY KEY (journalme, waverr, account_id))"
        )
        delay = 30
        while True:
            try:
                success = run_cycle(args, client, state)
            except (httpx.HTTPError, ValueError, sqlite3.OperationalError) as exc:
                print(f"Synchronization unavailable ({type(exc).__name__}).", flush=True)
                success = False
            if not args.watch:
                return 0 if success else 1
            time.sleep(300 if success else delay)
            delay = 30 if success else min(delay * 2, 300)


if __name__ == "__main__":
    raise SystemExit(main())
