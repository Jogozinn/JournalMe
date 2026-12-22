"""An account-scoped credential for the Research Pack reader."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import BrokerConnection, TradingAccount, User

RESEARCH_CONNECTION = "research_export"
TOKEN_PREFIX = "jmresearch"
IDLE_LEASE = timedelta(days=30)
MAX_LIFETIME = timedelta(days=180)


def owner_grant(db: Session, user: User) -> BrokerConnection | None:
    return db.scalar(select(BrokerConnection).where(
        BrokerConnection.user_id == user.id,
        BrokerConnection.provider == "waverr",
        BrokerConnection.connection_type == RESEARCH_CONNECTION,
        BrokerConnection.external_account_id == "research-sync",
    ).with_for_update().execution_options(populate_existing=True))


def issue(db: Session, user: User, accounts: list[UUID]) -> tuple[BrokerConnection, str]:
    db.execute(select(User.id).where(User.id == user.id).with_for_update())
    owned = set(db.scalars(select(TradingAccount.id).where(
        TradingAccount.id.in_(accounts), TradingAccount.user_id == user.id,
    )))
    if owned != set(accounts):
        raise HTTPException(404, "A selected account was not found.")
    grant = owner_grant(db, user)
    if grant is None:
        grant = BrokerConnection(
            user_id=user.id, provider="waverr", connection_type=RESEARCH_CONNECTION,
            display_name="WaveRR Research Sync", external_account_id="research-sync",
        )
        db.add(grant)
        db.flush()
    token = f"{TOKEN_PREFIX}.{grant.id}.{secrets.token_urlsafe(32)}"
    now = datetime.now(timezone.utc)
    grant.bridge_token_hash = hashlib.sha256(token.encode()).hexdigest()
    grant.bridge_token_created_at = now
    grant.status = "authorized"
    grant.metadata_json = {
        "account_ids": sorted(map(str, owned)),
        "expires_at": (now + IDLE_LEASE).isoformat(),
        "rotate_by": (now + MAX_LIFETIME).isoformat(),
    }
    db.commit()
    return grant, token


def authenticate(db: Session, token: str | None, *, renew: bool = False) -> BrokerConnection:
    denied = HTTPException(401, "Research sync credential is invalid, expired or revoked.")
    parts = (token or "").split(".", 2)
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        raise denied
    try:
        grant_id = UUID(parts[1])
    except ValueError as exc:
        raise denied from exc
    query = select(BrokerConnection).where(
        BrokerConnection.id == grant_id, BrokerConnection.provider == "waverr",
        BrokerConnection.connection_type == RESEARCH_CONNECTION,
    )
    grant = db.scalar(query.with_for_update() if renew else query)
    if grant is None or grant.status != "authorized" or not grant.bridge_token_hash:
        raise denied
    if not hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), grant.bridge_token_hash):
        raise denied
    metadata = grant.metadata_json
    now = datetime.now(timezone.utc)
    expires = datetime.fromisoformat(metadata["expires_at"])
    rotate_by = datetime.fromisoformat(metadata["rotate_by"])
    if now >= min(expires, rotate_by):
        raise denied
    renewed_until = min(now + IDLE_LEASE, rotate_by)
    if renew and expires < now + timedelta(days=10) and renewed_until > expires:
        grant.metadata_json = {**metadata, "expires_at": renewed_until.isoformat()}
        db.commit()
    return grant
