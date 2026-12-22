"""Read-only interpretation of existing bridge telemetry; never authorizes sources."""
from datetime import datetime, timezone
from typing import Any
from app.config import LOCAL_SERVICES

def _aware(value):
    if not value: return None
    if isinstance(value, str):
        try: value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError: return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

def bridge_health(*, status: str, last_seen_at, last_sync_at, metadata: dict[str, Any], source_metadata=None, installation_last_seen_at=None, installation_status=None, now=None):
    now = _aware(now) or datetime.now(timezone.utc)
    seen, success = _aware(last_seen_at), _aware(last_sync_at)
    failed = _aware(metadata.get("last_failure_at"))
    pending = metadata.get("pending_uploads")
    legacy = metadata.get("legacy_pending_uploads")
    failure = metadata.get("last_failure_code")
    failure_state = "NONE" if not failure else "HISTORICAL_AFTER_LATER_SUCCESS" if success and failed and success > failed else "UNRESOLVED_OR_UNATTRIBUTED"
    heartbeat_seen = _aware(installation_last_seen_at) if source_metadata is not None else seen
    age = (now - heartbeat_seen).total_seconds() if heartbeat_seen else None
    heartbeat_status = installation_status if source_metadata is not None else status
    heartbeat_state = "DISCONNECTED" if heartbeat_status in {"removed", "revoked", "disabled"} else "UNKNOWN" if age is None or age < -5 else "STALE" if age > LOCAL_SERVICES["bridgeFreshnessSeconds"] else "CONNECTED"
    state = "DISCONNECTED" if status == "removed" else "PENDING_AUTHORIZATION" if status == "pending" else heartbeat_state
    discovery_age = (now - seen).total_seconds() if seen else None
    discovery_state = "UNKNOWN" if discovery_age is None or discovery_age < -5 else "RECENT" if discovery_age <= LOCAL_SERVICES["bridgeFreshnessSeconds"] else "NOT_RECENT"
    source = source_metadata if source_metadata is not None else metadata
    active_batch = source.get("active_execution_batch") or {}
    completed_batch = source.get("last_completed_execution_batch") or {}
    return {"state": state, "heartbeat_age_seconds": age, "heartbeat_state": heartbeat_state,
            "heartbeat_scope": "INSTALLATION" if source_metadata is not None else "CONNECTION",
            "last_heartbeat_at": heartbeat_seen.isoformat() if heartbeat_seen else None,
            "source_discovery_state": discovery_state, "last_account_discovery_at": seen.isoformat() if seen else None, "last_successful_ingestion_at": success.isoformat() if success else None,
            "last_attempted_ingestion_at": metadata.get("last_attempted_upload_at"),
            "pending_uploads": pending, "legacy_pending_uploads": legacy,
            "reconciliation_records": metadata.get("reconciliation_records"),
            "failure_state": failure_state, "failure_scope": "INSTALLATION" if source_metadata is not None else "CONNECTION",
            "last_failure_code": failure, "last_failure_at": failed.isoformat() if failed else None,
            "active_replay_batch": bool(active_batch),
            "known_missing_replay_executions": active_batch.get("missing_count"),
            "last_completed_replay_at": completed_batch.get("completed_at"),
            "last_replay_first_execution_at": completed_batch.get("first_execution_at"),
            "last_replay_last_execution_at": completed_batch.get("last_execution_at"),
            "last_balance_observation_at": (source.get("account_snapshot") or {}).get("captured_at"),
            "execution_completeness": "UNKNOWN_WITHOUT_BROKER_HISTORY"}
