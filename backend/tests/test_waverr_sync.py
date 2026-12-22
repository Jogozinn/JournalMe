import argparse
import io
import json
import sqlite3
import zipfile
from uuid import uuid4

import httpx

from tools.sync_waverr_research import complete_media, run_cycle


def test_poll_resumes_owned_accounts_independently_after_failed_import(monkeypatch):
    first, second = uuid4(), uuid4()
    imported = []
    attempted = []
    revision = "initial"
    fail_second = True

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            assert "Authorization" not in request.headers
            return httpx.Response(200, json={"product": "WaveRR"})
        if request.url.path == "/api/v1/exports/waverr-research.zip":
            assert request.headers["Authorization"] == "Bearer owner-token"
            account = request.url.params["account_id"]
            tag = f'W/"{account}-{revision}"'
            if request.headers.get("If-None-Match") == tag:
                return httpx.Response(304, headers={"ETag": tag})
            payload = io.BytesIO()
            with zipfile.ZipFile(payload, "w") as pack:
                pack.writestr("manifest.json", json.dumps({
                    "product": "JournalMe", "export_type": "waverr_research_pack",
                    "schema_version": 3, "account": {"id": account}, "dataset_counts": {"trades": 2},
                }))
            return httpx.Response(200, headers={"ETag": tag}, content=payload.getvalue())
        assert request.url.path == "/research/journalme/import"
        assert request.url.params["sync"] == "true"
        assert request.headers["Authorization"] == "Bearer research-token"
        with zipfile.ZipFile(io.BytesIO(request.content)) as pack:
            account = json.loads(pack.read("manifest.json"))["account"]["id"]
        attempted.append(account)
        if account == str(second) and fail_second:
            return httpx.Response(503)
        imported.append(account)
        return httpx.Response(200, json={"status": "IMPORTED", "eligible_trades": 1})

    monkeypatch.setenv("JOURNALME_SYNC_ACCESS_TOKEN", "owner-token")
    args = argparse.Namespace(
        journalme="https://journal.example/api/v1", waverr="http://127.0.0.1:8010",
        account=[first, second], research_token="research-token",
    )
    with sqlite3.connect(":memory:") as state, httpx.Client(
        transport=httpx.MockTransport(handler)
    ) as client:
        state.execute(
            "CREATE TABLE checkpoints(journalme,waverr,account_id,result,"
            "PRIMARY KEY (journalme,waverr,account_id))"
        )
        assert not run_cycle(args, client, state)
        assert imported == [str(first)]
        fail_second = False
        assert run_cycle(args, client, state)
        assert attempted == [str(first), str(second), str(second)]
        assert run_cycle(args, client, state)
        assert imported == [str(first), str(second)]
        revision = "corrected"
        assert run_cycle(args, client, state)
        assert imported == [str(first), str(second), str(first), str(second)]


def test_media_rehydration_reuses_cached_bytes_only_with_matching_account():
    account = uuid4()
    reference = "a" * 64
    member = "episodes/source/screenshots/chart.png"
    manifest = {"transport_media_refs": {member: reference}}

    def pack(with_media: bool) -> io.BytesIO:
        result = io.BytesIO()
        with zipfile.ZipFile(result, "w") as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            if with_media:
                archive.writestr(member, b"original screenshot")
        return result

    with sqlite3.connect(":memory:") as state:
        state.execute(
            "CREATE TABLE sync_media(account_id,ref,content,digest,touched,PRIMARY KEY(account_id,ref))"
        )
        complete_media(pack(True), manifest, state, account)
        reconstructed = complete_media(pack(False), manifest, state, account)
        with zipfile.ZipFile(io.BytesIO(reconstructed)) as archive:
            assert archive.read(member) == b"original screenshot"
        import pytest
        with pytest.raises(ValueError, match="cached media"):
            complete_media(pack(False), manifest, state, uuid4())
