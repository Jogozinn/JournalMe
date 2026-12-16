from datetime import datetime,timedelta,timezone
from pathlib import Path
import importlib
import app.config as config
from app.config import BACKEND_ROOT,LOCAL_SERVICES,Settings
from app.services.bridge_health import bridge_health

NOW=datetime(2026,12,14,18,0,tzinfo=timezone.utc)

def test_service_defaults_are_shared_and_local_paths_do_not_depend_on_cwd(monkeypatch):
    with monkeypatch.context() as clean:
        clean.delenv('DATABASE_URL',raising=False)
        clean.delenv('JOURNALME_STORAGE_PATH',raising=False)
        clean.chdir(Path(__file__).parent)
        importlib.reload(config)
        settings=config.Settings()
        assert settings.api_port == LOCAL_SERVICES['apiPort'] == 8066
        assert settings.database_url == 'sqlite:///'+(BACKEND_ROOT/'journalme.db').as_posix()
        assert settings.storage_path == BACKEND_ROOT/'storage'
    importlib.reload(config)

def test_bridge_health_keeps_failure_history_but_distinguishes_later_success():
    result=bridge_health(status='connected',last_seen_at=NOW,last_sync_at=NOW-timedelta(minutes=1),
       metadata={'pending_uploads':0,'legacy_pending_uploads':0,'last_failure_code':'HTTP 409','last_failure_at':(NOW-timedelta(minutes=3)).isoformat()},now=NOW)
    assert result['state']=='CONNECTED'
    assert result['failure_state']=='HISTORICAL_AFTER_LATER_SUCCESS'
    assert result['last_failure_code']=='HTTP 409'
    assert result['last_attempted_ingestion_at'] is None
    assert result['execution_completeness']=='UNKNOWN_WITHOUT_BROKER_HISTORY'

def test_bridge_source_batch_is_not_read_from_installation_metadata():
    result=bridge_health(status='connected',last_seen_at=NOW,last_sync_at=None,metadata={'pending_uploads':3},
       source_metadata={'active_execution_batch':{'id':'synthetic'}},now=NOW)
    assert result['active_replay_batch'] is True
    assert result['pending_uploads']==3
    assert result['failure_scope']=='INSTALLATION'

def test_bridge_diagnostics_distinguish_disabled_pending_missing_and_stale():
    assert bridge_health(status='removed',last_seen_at=NOW,last_sync_at=None,metadata={},now=NOW)['state']=='DISCONNECTED'
    assert bridge_health(status='pending',last_seen_at=NOW,last_sync_at=None,metadata={},now=NOW)['state']=='PENDING_AUTHORIZATION'
    assert bridge_health(status='connected',last_seen_at=None,last_sync_at=None,metadata={},now=NOW)['state']=='UNKNOWN'
    assert bridge_health(status='connected',last_seen_at=NOW-timedelta(minutes=5),last_sync_at=None,metadata={},now=NOW)['state']=='STALE'


def test_fresh_installation_heartbeat_does_not_require_recent_account_executions():
    result=bridge_health(status='connected',last_seen_at=NOW-timedelta(days=1),last_sync_at=NOW-timedelta(days=2),metadata={'pending_uploads':0},source_metadata={},installation_last_seen_at=NOW,installation_status='connected',now=NOW)
    assert result['state']=='CONNECTED' and result['heartbeat_state']=='CONNECTED'
    assert result['heartbeat_scope']=='INSTALLATION'
    assert result['source_discovery_state']=='NOT_RECENT'
    assert result['last_successful_ingestion_at']==(NOW-timedelta(days=2)).isoformat()
    assert result['execution_completeness']=='UNKNOWN_WITHOUT_BROKER_HISTORY'

def test_live_installation_does_not_authorize_pending_sources_or_hide_revocation():
    values=dict(last_seen_at=NOW,last_sync_at=None,metadata={},source_metadata={},installation_last_seen_at=NOW,now=NOW)
    assert bridge_health(status='pending',installation_status='connected',**values)['state']=='PENDING_AUTHORIZATION'
    assert bridge_health(status='connected',installation_status='removed',**values)['state']=='DISCONNECTED'
