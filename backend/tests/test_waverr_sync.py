import argparse
import io
import json
import sqlite3
import zipfile
from uuid import uuid4

import httpx

from tools.sync_waverr_research import complete_media, run_cycle, wait_for_core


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


def test_startup_wait_retries_without_credentials(monkeypatch):
    responses = iter([httpx.Response(503), httpx.Response(200, json={"product": "WaveRR"})])
    observed = []

    def health(request):
        observed.append(request.url.path)
        assert "Authorization" not in request.headers
        return next(responses)

    monkeypatch.setattr("tools.sync_waverr_research.time.sleep", lambda _: None)
    with httpx.Client(transport=httpx.MockTransport(health)) as client:
        assert wait_for_core(client, "http://127.0.0.1:8010", 2)
    assert observed == ["/health", "/health"]


def test_managed_stop_finishes_current_poll_and_publishes_its_status(tmp_path, monkeypatch):
    from tools import sync_waverr_research as sync

    state = tmp_path / "sync.sqlite3"
    stop = tmp_path / "stop"
    args = argparse.Namespace(
        state=state,
        journalme="https://journalme.example/api/v1",
        waverr="http://127.0.0.1:8010",
        wait_core_seconds=0,
        watch=True,
        stop_file=stop,
    )
    attempts = []

    def poll(options, _client, _connection):
        attempts.append(options.state)
        stop.touch()
        return True

    monkeypatch.setattr(sync, "run_cycle", poll)
    assert sync.watch(args) == 0
    assert attempts == [state]
    with sqlite3.connect(state) as connection:
        receipt = json.loads(connection.execute("SELECT result FROM runner_status").fetchone()[0])
    assert receipt["last_attempt_utc"]
    assert receipt["last_error"] is None
