"""Pull selected JournalMe Research Packs into an existing local WaveRR instance."""
from __future__ import annotations

import argparse
import ctypes
import errno
import getpass
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import time
import zipfile
from contextlib import closing, contextmanager
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx

MAX_PACK_BYTES = 64 * 1024 * 1024
LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def dpapi(data: bytes, *, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise ValueError("Windows user DPAPI is required for the local credential file.")
    source = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    input_blob, output_blob = DataBlob(len(data), source), DataBlob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    protect = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    description = None if decrypt else ctypes.c_wchar_p("JournalMe research authorization")
    if not protect(ctypes.byref(input_blob), description, None, None, None, 1, ctypes.byref(output_blob)):
        raise ValueError("Windows could not access the research credential.")
    try:
        return ctypes.string_at(output_blob.data, output_blob.size)
    finally:
        kernel.LocalFree(output_blob.data)


def save_credential(path: Path, journalme: str, token: str) -> None:
    protected = dpapi(json.dumps({"endpoint": journalme, "credential": token}).encode(), decrypt=False)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(protected)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load_credential(path: Path, journalme: str) -> str:
    stored = json.loads(dpapi(path.read_bytes(), decrypt=True))
    if stored["endpoint"] != journalme:
        raise ValueError("The research credential belongs to a different JournalMe endpoint.")
    return stored["credential"]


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


def complete_media(
    payload: io.BytesIO, manifest: dict, state: sqlite3.Connection, account: UUID
) -> bytes:
    refs = manifest.get("transport_media_refs", {})
    if not isinstance(refs, dict) or len(refs) > 5000:
        raise ValueError("Unexpected media manifest.")
    if not refs:
        return payload.getvalue()
    with zipfile.ZipFile(payload) as source:
        members = source.infolist()
        if len({entry.filename for entry in members}) != len(members):
            raise ValueError("Duplicate research pack members.")
        if sum(entry.file_size for entry in members) > 128 * 1024 * 1024:
            raise ValueError("Expanded transfer exceeds the media cache limit.")
        missing = {}
        expanded_bytes = sum(entry.file_size for entry in members)
        for member, reference in refs.items():
            if (not member.startswith(("episodes/", "legacy_captures/", "dataset/attachments/"))
                    or not isinstance(reference, str) or len(reference) != 64
                    or any(ch not in "0123456789abcdef" for ch in reference)):
                raise ValueError("Invalid media reference.")
            try:
                data = source.read(member)
            except KeyError:
                cached = state.execute(
                    "SELECT content,digest FROM sync_media WHERE account_id=? AND ref=?",
                    (str(account), reference),
                ).fetchone()
                if not cached or hashlib.sha256(cached[0]).hexdigest() != cached[1]:
                    state.execute("DELETE FROM sync_media WHERE account_id=? AND ref=?", (str(account), reference))
                    raise ValueError("A cached media member is unavailable. The next poll will request it again.")
                data = cached[0]
                expanded_bytes += len(data)
                if expanded_bytes > 128 * 1024 * 1024:
                    raise ValueError("Expanded transfer exceeds the media cache limit.")
                missing[member] = data
            state.execute(
                "INSERT OR REPLACE INTO sync_media VALUES(?,?,?,?,?)",
                (str(account), reference, data, hashlib.sha256(data).hexdigest(), time.time_ns()),
            )
        retained_bytes = state.execute("SELECT COALESCE(SUM(length(content)),0) FROM sync_media").fetchone()[0]
        if retained_bytes > MAX_PACK_BYTES:
            state.execute(
                "DELETE FROM sync_media WHERE rowid IN (SELECT rowid FROM ("
                "SELECT rowid,SUM(length(content)) OVER (ORDER BY touched DESC,rowid DESC) AS retained "
                "FROM sync_media) WHERE retained > ?)", (MAX_PACK_BYTES,),
            )
        if not missing:
            return payload.getvalue()
        complete = io.BytesIO()
        with zipfile.ZipFile(complete, "w", zipfile.ZIP_DEFLATED) as bundle:
            for entry in members:
                bundle.writestr(entry.filename, source.read(entry))
            for member, data in missing.items():
                bundle.writestr(member, data)
        if complete.tell() > MAX_PACK_BYTES:
            raise ValueError("Reconstructed pack exceeds WaveRR's transfer limit.")
        return complete.getvalue()


def sync_account(
    client: httpx.Client,
    *,
    journalme: str,
    waverr: str,
    account: UUID,
    export_token: str | None,
    research_token: str,
    etag: str | None,
    scoped: bool = False,
    state: sqlite3.Connection | None = None,
) -> dict:
    headers = {"Authorization": f"Bearer {export_token}"} if export_token else {}
    if etag:
        headers["If-None-Match"] = etag
    delta = scoped and state is not None
    options = {}
    if delta:
        known = state.execute(
            "SELECT ref FROM sync_media WHERE account_id=? ORDER BY touched DESC LIMIT 512",
            (str(account),),
        )
        options["json"] = {"known_media": [row[0] for row in known]}
    with client.stream(
        "POST" if delta else "GET",
        f"{journalme}/{'research-sync/pack' if scoped else 'exports/waverr-research.zip'}",
        params={"account_id": str(account), "sync": "true"}, headers=headers, **options,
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
        content=complete_media(payload, manifest, state, account) if delta else payload.getvalue(),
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

    credential_file = getattr(args, "credential_file", None)
    token = os.getenv("JOURNALME_SYNC_ACCESS_TOKEN")
    accounts = args.account
    if credential_file is not None:
        token = load_credential(credential_file, args.journalme)
        lease = client.post(
            f"{args.journalme}/research-sync/lease", headers={"Authorization": f"Bearer {token}"},
        )
        lease.raise_for_status()
        grant = lease.json()
        args.lease_until = grant.get("expires_at")
        args.rotate_by = grant.get("rotate_by")
        authorized = {UUID(value) for value in grant["account_ids"]}
        accounts = args.account or sorted(authorized)
        if not accounts or not set(accounts) <= authorized:
            raise ValueError("The requested accounts are outside the owner's active authorization.")
        state.execute(
            "CREATE TABLE IF NOT EXISTS sync_media(account_id TEXT,ref TEXT, content BLOB,"
            "digest TEXT,touched INTEGER,PRIMARY KEY(account_id,ref))"
        )

    all_succeeded = True
    for account in accounts:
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
                    export_token=token, scoped=credential_file is not None, state=state,
                    research_token=args.research_token, etag=previous.get("etag"),
                )
            except (httpx.HTTPError, ValueError, KeyError, zipfile.BadZipFile) as exc:
                all_succeeded = False
                error = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                print(f"{account}: {error}", flush=True)
                result = {**previous, "last_error": error}
            else:
                checked_at = datetime.now(timezone.utc).isoformat()
                result = {**previous, **result, "last_error": None, "last_success_utc": checked_at}
                if result["status"] != "UNCHANGED":
                    result["last_acknowledged_pack_utc"] = checked_at
                print(f"{account}: {result['status']}", flush=True)
            state.execute(
                "INSERT INTO checkpoints VALUES(?,?,?,?) ON CONFLICT DO UPDATE SET result=excluded.result",
                (*key, json.dumps(result)),
            )
    return all_succeeded


def wait_for_core(client: httpx.Client, waverr: str, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            response = client.get(f"{waverr}/health", timeout=min(remaining, 2.0))
            if response.is_success:
                payload = response.json()
                if isinstance(payload, dict) and payload.get("product") == "WaveRR":
                    return True
        except (httpx.HTTPError, ValueError):
            pass
        time.sleep(min(max(0.0, deadline - time.monotonic()), 1.0))
    return False


@contextmanager
def sync_lease(state: Path):
    """Serialize pollers using the same durable checkpoint across launchers."""
    path = state.resolve().with_suffix(".sync.lock")
    with path.open("a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journalme", default="http://127.0.0.1:8066/api/v1")
    parser.add_argument("--waverr", default="http://127.0.0.1:8010")
    parser.add_argument("--account", action="append", type=UUID, default=[])
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--stop-file", type=Path)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--credential-file", type=Path)
    parser.add_argument("--store-credential", action="store_true")
    parser.add_argument("--wait-core-seconds", type=float, default=0)
    args = parser.parse_args()
    if not 0 <= args.wait_core_seconds <= 300:
        parser.error("--wait-core-seconds must be in the range 0 to 300.")
    if args.status:
        if not args.state.is_file():
            parser.error("No checkpoint has been written.")
        with closing(sqlite3.connect(args.state.resolve().as_uri() + "?mode=ro", uri=True)) as state:
            if state.execute("SELECT 1 FROM sqlite_master WHERE name='runner_status'").fetchone():
                for (result,) in state.execute("SELECT result FROM runner_status ORDER BY journalme,waverr"):
                    print(json.dumps({"runner": json.loads(result)}))
            for account, result in state.execute("SELECT account_id, result FROM checkpoints ORDER BY account_id"):
                print(json.dumps({"account_id": account, **json.loads(result)}))
        return 0
    try:
        args.journalme = endpoint(args.journalme, local=False)
        args.waverr = endpoint(args.waverr, local=True)
    except ValueError as exc:
        parser.error(str(exc))
    if args.store_credential:
        if not args.credential_file:
            parser.error("Specify --credential-file to store the owner-approved credential.")
        secret = getpass.getpass("WaveRR research credential: ").strip()
        try:
            if not secret.startswith("jmresearch."):
                raise ValueError("A JournalMe research credential is required.")
            with httpx.Client(timeout=30, trust_env=False, follow_redirects=False) as client:
                response = client.post(
                    f"{args.journalme}/research-sync/lease",
                    headers={"Authorization": f"Bearer {secret}"},
                )
                response.raise_for_status()
            save_credential(args.credential_file, args.journalme, secret)
        except (httpx.HTTPError, OSError, ValueError):
            parser.error("The credential could not be verified or stored.")
        print("Credential verified and protected for this Windows user.")
        return 0
    args.research_token = os.getenv("WAVERR_JOURNALME_RESEARCH_TOKEN")
    args.account = list(dict.fromkeys(args.account))
    if len(args.account) > 32 or (not args.account and not args.credential_file) or not args.research_token:
        parser.error("Select accounts or provide a scoped credential, and set WAVERR_JOURNALME_RESEARCH_TOKEN.")
    if (urlsplit(args.journalme).hostname not in LOOPBACK
            and not args.credential_file and not os.getenv("JOURNALME_SYNC_ACCESS_TOKEN")):
        parser.error("Hosted JournalMe requires a current JOURNALME_SYNC_ACCESS_TOKEN.")

    try:
        with sync_lease(args.state):
            return watch(args)
    except OSError as exc:
        if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
            raise
        print("JournalMe sync checkpoint is already owned or its lease cannot be opened.", flush=True)
        return 3


def watch(args: argparse.Namespace) -> int:
    with closing(sqlite3.connect(args.state, timeout=5)) as state, httpx.Client(
        timeout=60, trust_env=False, follow_redirects=False
    ) as client:
        if args.wait_core_seconds and not wait_for_core(client, args.waverr, args.wait_core_seconds):
            print("WaveRR startup readiness deadline elapsed.", flush=True)
            if not args.watch:
                return 1
        state.execute(
            "CREATE TABLE IF NOT EXISTS checkpoints (journalme TEXT, waverr TEXT, account_id TEXT, "
            "result TEXT NOT NULL, PRIMARY KEY (journalme, waverr, account_id))"
        )
        state.execute(
            "CREATE TABLE IF NOT EXISTS runner_status (journalme TEXT,waverr TEXT,result TEXT NOT NULL,"
            "PRIMARY KEY(journalme,waverr))"
        )
        delay = 30
        while not (args.stop_file and args.stop_file.exists()):
            error = None
            try:
                success = run_cycle(args, client, state)
            except (httpx.HTTPError, OSError, ValueError, sqlite3.OperationalError) as exc:
                error = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                print(f"Synchronization unavailable ({error}).", flush=True)
                success = False
            try:
                with state:
                    state.execute(
                        "INSERT OR REPLACE INTO runner_status VALUES(?,?,?)",
                        (args.journalme, args.waverr, json.dumps({
                            "last_attempt_utc": datetime.now(timezone.utc).isoformat(),
                            "last_error": error or (None if success else "See account checkpoints."),
                            "lease_expires_at": getattr(args, "lease_until", None),
                            "rotate_by": getattr(args, "rotate_by", None),
                        })),
                    )
            except sqlite3.OperationalError:
                print("Synchronization status could not be saved.", flush=True)
            if not args.watch:
                return 0 if success else 1
            deadline = time.monotonic() + (300 if success else delay)
            while time.monotonic() < deadline:
                if args.stop_file and args.stop_file.exists():
                    return 0
                time.sleep(min(1, max(0, deadline - time.monotonic())))
            delay = 30 if success else min(delay * 2, 300)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
