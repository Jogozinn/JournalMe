from __future__ import annotations

import calendar as month_calendar
import hashlib
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.auth import get_current_user
from app.config import get_settings
from app.database import get_db
from app.domain import TradeSide
from app.models import (
    AccountLifecycleStatus,
    AccountPromotion,
    Attachment,
    BrokerConnection,
    BrokerExecutionEvent,
    CashTransaction,
    DailyBalance,
    DailyJournal,
    Fill,
    Goal,
    ImportFile,
    ImportSession,
    ImportStatus,
    Order,
    Playbook,
    PropRuleProfile,
    PropRuleProfileVersion,
    PushSubscription,
    Tag,
    Trade,
    TradeJournal,
    TradeSequence,
    TradeSequenceTrade,
    TradingAccount,
    User,
    UserPreference,
)
from app.schemas import (
    AccountCreate,
    AccountFromPresetCreate,
    AccountPromotionCorrection,
    AccountPromotionCreate,
    AccountUpdate,
    BrokerBridgeAccountSnapshot,
    BrokerBridgeExecutionBatch,
    BrokerBridgeExecutionIngest,
    BrokerBridgeHeartbeat,
    BrokerBridgeSourceAccount,
    BrokerBridgeSourceMapping,
    BrokerConnectionCreate,
    BrokerConnectionUpdate,
    BrokerExecutionIngest,
    DailyJournalUpdate,
    GoalCreate,
    GoalUpdate,
    PropPresetApply,
    PropRuleUpdate,
    PushPreferencesUpdate,
    PushSubscriptionCreate,
    PushSubscriptionDelete,
    TagCreate,
    TagUpdate,
    TradeJournalUpdate,
    TradeSequenceSave,
)
from app.seed import seed_default_tags
from app.services import account_lifecycle
from app.services.balance import (
    BalanceResolution,
    latest_balance_revisions,
    resolve_account_balance,
    resolve_account_balances,
)
from app.services.broker_bridge_auth import (
    authenticate_bridge_token,
    issue_bridge_token,
    revoke_bridge_token,
)
from app.services.bridge_health import bridge_health
from app.services.broker_ingestion import materialize_closed_trades
from app.services.import_sessions import build_preview, commit_import
from app.services.importer import (
    ImportReportValidationError,
    ParsedReport,
    ReportType,
    exact_duplicate_count,
    parse_report,
)
from app.services.instrument_identity import canonical_contract_key, root_symbol
from app.services.intelligence import build_intelligence_overview
from app.services.decision_evidence import summarize_decision_evidence, trade_evidence
from app.services.presets import (
    PresetConfigurationError,
    PresetReplacementRequired,
    apply_preset,
    list_preset_catalog,
)
from app.services.prop_rules import (
    create_profile_version,
    ensure_open_cycle,
    latest_profile_version,
    lucidflex_funded_50k_preset,
)
from app.services.push_notifications import (
    PushNotice,
    endpoint_hash,
    merged_push_preferences,
    push_configured,
    send_push_to_user,
)
from app.services.review import day_review_status, review_rules, trade_review_statuses
from app.services.trade_ledger import reconcile_trade_ledger, trading_activity_summary
from app.services.trading_calendar import (
    current_day_for_account,
    fill_trade_date_map,
    group_trades_by_day,
    trade_day_for_trade,
)
from app.storage import StorageProvider, get_storage_provider

router = APIRouter()
Db = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]
bridge_bearer = HTTPBearer(auto_error=False)


def _bridge_connection_auth(
    db: Annotated[Session, Depends(get_db)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bridge_bearer)],
) -> BrokerConnection:
    token = credentials.credentials if credentials else None
    return authenticate_bridge_token(db, token)


BridgeConnectionAuth = Annotated[BrokerConnection, Depends(_bridge_connection_auth)]


def _storage() -> StorageProvider:
    return get_storage_provider(get_settings())


def _trade_review_navigation(
    db: Session,
    user: User,
    trade: Trade,
    *,
    date_mode: str = "trading",
) -> dict[str, Any]:
    account = _account_or_404(db, user, trade.account_id)
    trades = list(
        db.scalars(
            select(Trade)
            .where(Trade.account_id == account.id)
            .order_by(Trade.entry_timestamp.asc(), Trade.id.asc())
        ).all()
    )
    fill_dates = fill_trade_date_map(db, [item.id for item in trades]) if date_mode == "trading" else {}
    selected_day = trade_day_for_trade(
        trade, account, mode=date_mode, fill_dates=fill_dates
    )
    day_trades = [
        item
        for item in trades
        if trade_day_for_trade(item, account, mode=date_mode, fill_dates=fill_dates)
        == selected_day
    ]
    try:
        index = next(position for position, item in enumerate(day_trades) if item.id == trade.id)
    except StopIteration:
        index = 0
    return {
        "previous_trade_id": str(day_trades[index - 1].id) if index > 0 else None,
        "next_trade_id": (
            str(day_trades[index + 1].id) if index + 1 < len(day_trades) else None
        ),
        "review_position": {
            "index": index + 1,
            "count": len(day_trades),
            "date": selected_day.isoformat(),
            "date_mode": date_mode,
        },
    }


def _trade_detail_payload(
    db: Session,
    user: User,
    trade: Trade,
    *,
    date_mode: str = "trading",
) -> dict[str, Any]:
    payload = _trade_dict(trade, detail=True)
    payload.update(_trade_review_navigation(db, user, trade, date_mode=date_mode))
    evidence = trade_evidence(db, user.id, [trade])[trade.id]
    payload["decision_evidence"] = {
        "intent": "prospective_context" if any(row["stage"] == "decision_time" for row in evidence) else "unknown",
        "captures": evidence,
    }
    return payload


def _trade_sequence_payload(
    db: Session,
    user: User,
    sequence: TradeSequence,
) -> dict[str, Any]:
    account = _account_or_404(db, user, sequence.account_id)
    links = list(
        db.scalars(
            select(TradeSequenceTrade)
            .options(
                selectinload(TradeSequenceTrade.trade).selectinload(Trade.tags),
                selectinload(TradeSequenceTrade.trade).selectinload(Trade.journal),
            )
            .where(TradeSequenceTrade.sequence_id == sequence.id)
            .order_by(TradeSequenceTrade.sort_order.asc(), TradeSequenceTrade.created_at.asc())
        ).all()
    )
    trades = [link.trade for link in links]
    statuses = trade_review_statuses(db, user.id, trades) if trades else {}
    net = sum((trade.net_pnl for trade in trades), Decimal("0"))
    gross = sum((trade.gross_pnl for trade in trades), Decimal("0"))
    fees_known = all(trade.fees is not None for trade in trades)
    fees = sum((trade.fees or Decimal("0") for trade in trades), Decimal("0"))
    fill_dates = fill_trade_date_map(db, [trade.id for trade in trades]) if trades else {}
    trading_dates = sorted(
        {trade_day_for_trade(trade, account, fill_dates=fill_dates) for trade in trades}
    )
    return {
        "id": str(sequence.id),
        "account_id": str(sequence.account_id),
        "title": sequence.title,
        "thesis": sequence.thesis,
        "shared_context": sequence.shared_context,
        "lesson_learned": sequence.lesson_learned,
        "created_at": sequence.created_at.isoformat(),
        "updated_at": sequence.updated_at.isoformat(),
        "summary": {
            "trade_count": len(trades),
            "net_pnl": _decimal(net),
            "gross_pnl": _decimal(gross),
            "fees": _decimal(fees) if fees_known else None,
            "started_at": _timestamp(min((trade.entry_timestamp for trade in trades), default=None)),
            "ended_at": _timestamp(max((trade.exit_timestamp for trade in trades), default=None)),
            "trading_dates": [item.isoformat() for item in trading_dates],
        },
        "members": [
            {
                "trade": _trade_dict(link.trade),
                "note": link.note,
                "sort_order": link.sort_order,
                "review": statuses.get(link.trade_id),
            }
            for link in links
        ],
    }


def _account_or_404(db: Session, user: User, account_id: UUID) -> TradingAccount:
    account = db.scalar(
        select(TradingAccount).where(
            TradingAccount.id == account_id, TradingAccount.user_id == user.id
        )
    )
    if account is None:
        raise HTTPException(status_code=404, detail="Trading account not found.")
    return account


def _import_session_or_404(db: Session, user: User, session_id: UUID) -> ImportSession:
    item = db.scalar(
        select(ImportSession).where(
            ImportSession.id == session_id, ImportSession.user_id == user.id
        )
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Import session not found.")
    return item


def _trade_or_404(db: Session, user: User, trade_id: UUID) -> Trade:
    trade = db.scalar(
        select(Trade)
        .join(TradingAccount)
        .options(selectinload(Trade.tags), selectinload(Trade.journal))
        .where(Trade.id == trade_id, TradingAccount.user_id == user.id)
    )
    if trade is None:
        raise HTTPException(status_code=404, detail="Trade not found.")
    return trade


def _daily_journal_or_404(
    db: Session, user: User, journal_id: UUID
) -> DailyJournal:
    journal = db.scalar(
        select(DailyJournal)
        .join(TradingAccount)
        .where(
            DailyJournal.id == journal_id,
            TradingAccount.user_id == user.id,
        )
    )
    if journal is None:
        raise HTTPException(status_code=404, detail="Daily journal not found.")
    return journal


def _decimal(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _as_utc(value: datetime) -> datetime:
    """SQLite drops offsets; persisted timestamps are defined as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _timestamp(value: datetime | None) -> str | None:
    return _as_utc(value).isoformat() if value else None
def _as_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)



def _account_dict(
    account: TradingAccount,
    balance: BalanceResolution | None = None,
    profile: PropRuleProfile | None = None,
    net_pnl: Decimal | None = None,
) -> dict[str, Any]:
    result = {
        "id": str(account.id),
        "name": account.name,
        "external_account_id": account.external_account_id,
        "provider": account.provider,
        "account_type": account.account_type.value,
        "starting_balance": _decimal(account.starting_balance),
        "timezone": account.timezone,
        "currency": account.currency,
        "notes": account.notes,
        "active": account.active,
        "include_in_learning": account.include_in_learning,
        "lifecycle_status": account.lifecycle_status.value,
        "net_pnl": _decimal(net_pnl),
        **account_lifecycle.metadata(account),
    }
    if balance is not None:
        result["current_balance"] = _decimal(balance.resolved_current_balance)
        result["balance_resolution"] = balance.as_dict()
    result["configuration_required"] = bool(
        profile is not None and profile.configuration_state == "required"
    )
    result["active_plan"] = (
        {
            "preset_key": profile.preset_key,
            "plan_family": (
                "LucidFlex"
                if profile.preset_key == "lucidflex-funded-50k"
                else "LucidDaily"
                if profile.preset_key
                in {"lucid_daily_eval_50k", "lucid_daily_funded_50k"}
                else "Custom"
            ),
            "phase": (
                "Evaluation"
                if profile.preset_key == "lucid_daily_eval_50k"
                else "Funded"
            ),
            "account_size": _decimal(profile.starting_balance),
        }
        if profile is not None
        and profile.enabled
        and profile.configuration_state == "configured"
        else None
    )
    return result


def _trade_dict(trade: Trade, *, detail: bool = False) -> dict[str, Any]:
    result = {
        "id": str(trade.id),
        "account_id": str(trade.account_id),
        "symbol": trade.symbol,
        "root_symbol": trade.root_symbol,
        "side": trade.side.value,
        "quantity": _decimal(trade.contract_quantity),
        "entry_price": _decimal(trade.entry_price),
        "exit_price": _decimal(trade.exit_price),
        "gross_pnl": _decimal(trade.gross_pnl),
        "fees": _decimal(trade.fees),
        "net_pnl": _decimal(trade.net_pnl),
        "currency": trade.currency,
        "entry_timestamp": _timestamp(trade.entry_timestamp),
        "exit_timestamp": _timestamp(trade.exit_timestamp),
        "duration_seconds": trade.duration_seconds,
        "reconciliation_status": trade.reconciliation_status,
        "source": trade.source_quality,
        "tags": [
            {"id": str(tag.id), "name": tag.name, "category": tag.category.value}
            for tag in trade.tags
        ],
        "journaled": trade.journal is not None,
    }
    if detail:
        result.update(
            {
                "product": trade.product,
                "product_description": trade.product_description,
                "source_quality": trade.source_quality,
                "primary_import_session_id": (
                    str(trade.primary_import_session_id)
                    if trade.primary_import_session_id
                    else None
                ),
                "reconciliation_warnings": trade.source_payload.get("warnings", []),
                "journal": _journal_dict(trade.journal) if trade.journal else None,
            }
        )
    return result


def _journal_dict(journal: TradeJournal) -> dict[str, Any]:
    return {
        column.name: getattr(journal, column.name)
        for column in TradeJournal.__table__.columns
        if column.name not in {"trade_id", "created_at", "updated_at"}
    }


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "product": "JournalMe"}


@router.get("/public-config")
def public_config() -> dict[str, str | None]:
    """Browser-safe configuration for JournalMe web/Companion clients."""
    settings = get_settings()
    return {
        "auth_mode": "hosted" if settings.data_provider == "supabase" else "local",
        "supabase_url": settings.supabase_url if settings.data_provider == "supabase" else None,
        "supabase_anon_key": settings.supabase_anon_key if settings.data_provider == "supabase" else None,
    }


@router.get("/accounts")
def list_accounts(
    db: Db, user: CurrentUser, include_archived: bool = False
) -> list[dict[str, Any]]:
    statement = select(TradingAccount).where(TradingAccount.user_id == user.id)
    if not include_archived:
        statement = statement.where(TradingAccount.active.is_(True))
    accounts = db.scalars(statement.order_by(TradingAccount.created_at)).all()
    profiles = {
        item.account_id: item
        for item in db.scalars(
            select(PropRuleProfile).where(
                PropRuleProfile.account_id.in_([item.id for item in accounts])
            )
        ).all()
    }
    balances = resolve_account_balances(db, list(accounts))
    net_pnls = dict(
        db.execute(
            select(Trade.account_id, func.coalesce(func.sum(Trade.net_pnl), 0))
            .where(Trade.account_id.in_([item.id for item in accounts]))
            .group_by(Trade.account_id)
        ).all()
    ) if accounts else {}
    successors = dict(
        db.execute(
            select(AccountPromotion.predecessor_id, AccountPromotion.successor_id)
            .where(AccountPromotion.predecessor_id.in_([item.id for item in accounts]))
        ).all()
    ) if accounts else {}
    return [
        {
            **_account_dict(
                account, balances[account.id], profiles.get(account.id), net_pnls.get(account.id),
            ),
            "successor_account_id": str(successors[account.id]) if account.id in successors else None,
        }
        for account in accounts
    ]


@router.post("/accounts", status_code=status.HTTP_201_CREATED)
def create_account(payload: AccountCreate, db: Db, user: CurrentUser) -> dict[str, Any]:
    account = TradingAccount(user_id=user.id, **payload.model_dump())
    db.add(account)
    db.commit()
    db.refresh(account)
    return _account_dict(account, resolve_account_balance(db, account), None, Decimal("0"))


@router.post("/accounts/from-preset", status_code=status.HTTP_201_CREATED)
def create_account_from_preset(
    payload: AccountFromPresetCreate, db: Db, user: CurrentUser
) -> dict[str, Any]:
    if payload.preset.preset_key == "custom":
        return create_account(payload.account, db, user)
    account = TradingAccount(user_id=user.id, **payload.account.model_dump())
    db.add(account)
    db.flush()
    try:
        profile, version, _ = apply_preset(db, account, payload.preset)
    except PresetConfigurationError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return {
        "account": _account_dict(
            account, resolve_account_balance(db, account), profile
        ),
        "profile_id": str(profile.id),
        "profile_version": version.version_number,
    }


@router.get("/accounts/{account_id}")
def account_detail(account_id: UUID, db: Db, user: CurrentUser) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    profile = db.scalar(
        select(PropRuleProfile).where(PropRuleProfile.account_id == account.id)
    )
    return _account_dict(
        account,
        resolve_account_balance(db, account),
        profile,
        db.scalar(select(func.coalesce(func.sum(Trade.net_pnl), 0)).where(Trade.account_id == account.id)),
    )


@router.patch("/accounts/{account_id}")
def update_account(
    account_id: UUID, payload: AccountUpdate, db: Db, user: CurrentUser
) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    updates = payload.model_dump(exclude_unset=True)
    db.scalar(select(User).where(User.id == user.id).with_for_update())
    db.refresh(account)
    if any(
        key in updates and updates[key] is None
        for key in ("lifecycle_status", "account_type", "name", "active")
    ):
        raise HTTPException(422, "Account type, name, status and active flag cannot be null.")
    before = account_lifecycle.metadata(account)
    links = account_lifecycle.links_for(db, account.id)
    if links and any(key in updates for key in ("stage", "account_type")):
        candidate_type = updates.get("account_type") or account.account_type
        candidate_stage = updates.get("stage", account.stage) or (
            candidate_type.value if candidate_type.value in {"evaluation", "funded"} else "trading"
        )
        if candidate_stage != account_lifecycle.stage(account):
            raise HTTPException(409, "Correct promotion links before changing the account stage.")
    outgoing = next((x for x in links if x.predecessor_id == account.id), None)
    if outgoing:
        if "outcome" in updates and updates["outcome"] != "passed":
            raise HTTPException(409, "Correct the promotion before changing its passing outcome.")
        if updates.get("lifecycle_status") == AccountLifecycleStatus.BLOWN:
            raise HTTPException(409, "Correct the promotion before changing its passing outcome.")
        if updates.get("stage_started_on") and updates["stage_started_on"] > outgoing.promoted_on:
            raise HTTPException(422, "Stage start cannot follow promotion.")
    if "lifecycle_status" in updates and "outcome" not in updates:
        updates["outcome"] = {"passed": "passed", "blown": "failed"}.get(
            updates["lifecycle_status"].value, before["outcome"]
        )
    legacy_outcome = {"passed": "passed", "blown": "failed"}.get(
        updates.get("lifecycle_status")
    )
    if legacy_outcome and updates.get("outcome") != legacy_outcome:
        raise HTTPException(422, "Legacy passing/failure status must agree with the outcome.")
    if (
        "outcome" in updates and "lifecycle_status" not in updates
        and account.lifecycle_status != AccountLifecycleStatus.CLOSED
    ):
        updates["lifecycle_status"] = {
            "passed": AccountLifecycleStatus.PASSED,
            "failed": AccountLifecycleStatus.BLOWN,
        }.get(updates["outcome"], AccountLifecycleStatus.ACTIVE)
    for key, value in updates.items():
        setattr(account, key, value)
    after = account_lifecycle.metadata(account)
    if before != after:
        account_lifecycle.audit(db, account, "update", before, after)
    db.commit()
    profile = db.scalar(
        select(PropRuleProfile).where(PropRuleProfile.account_id == account.id)
    )
    return _account_dict(
        account,
        resolve_account_balance(db, account),
        profile,
        db.scalar(select(func.coalesce(func.sum(Trade.net_pnl), 0)).where(Trade.account_id == account.id)),
    )


@router.get("/account-journeys")
def account_journeys(db: Db, user: CurrentUser, account_id: UUID | None = None):
    return account_lifecycle.journey(db, user.id, account_id, _metrics)


@router.post("/accounts/{account_id}/promotion", status_code=201)
def promote_account(account_id: UUID, payload: AccountPromotionCreate, db: Db, user: CurrentUser):
    predecessor = _account_or_404(db, user, account_id)
    successor = _account_or_404(db, user, payload.successor_id)
    try:
        link = account_lifecycle.promote(db, predecessor, successor, payload.promoted_on)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "An account is already promoted or linked.") from exc
    return account_lifecycle.promotion_dict(link)


@router.delete("/accounts/{account_id}/promotion", status_code=204, response_model=None)
def correct_account_promotion(
    account_id: UUID, payload: AccountPromotionCorrection, db: Db, user: CurrentUser,
):
    account = _account_or_404(db, user, account_id)
    account_lifecycle.unlink(db, account, payload.reason)
    db.commit()


@router.post("/accounts/{account_id}/archive")
def archive_account(account_id: UUID, db: Db, user: CurrentUser) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    before = account_lifecycle.metadata(account)
    account.active = False
    account_lifecycle.audit(db, account, "archive", before, account_lifecycle.metadata(account))
    db.commit()
    return _account_dict(
        account,
        resolve_account_balance(db, account),
        db.scalar(select(PropRuleProfile).where(PropRuleProfile.account_id == account.id)),
        db.scalar(select(func.coalesce(func.sum(Trade.net_pnl), 0)).where(Trade.account_id == account.id)),
    )


@router.post("/accounts/{account_id}/restore")
def restore_account(account_id: UUID, db: Db, user: CurrentUser) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    before = account_lifecycle.metadata(account)
    account.active = True
    account_lifecycle.audit(db, account, "restore", before, account_lifecycle.metadata(account))
    db.commit()
    return _account_dict(
        account,
        resolve_account_balance(db, account),
        db.scalar(select(PropRuleProfile).where(PropRuleProfile.account_id == account.id)),
        db.scalar(select(func.coalesce(func.sum(Trade.net_pnl), 0)).where(Trade.account_id == account.id)),
    )


@router.delete("/accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
def deactivate_account(account_id: UUID, db: Db, user: CurrentUser) -> None:
    account = _account_or_404(db, user, account_id)
    before = account_lifecycle.metadata(account)
    account.active = False
    account_lifecycle.audit(db, account, "archive", before, account_lifecycle.metadata(account))
    db.commit()


@router.post("/imports/preview", status_code=status.HTTP_201_CREATED)
async def preview_import(
    db: Db,
    user: CurrentUser,
    files: Annotated[list[UploadFile], File(description="Tradovate CSV reports")],
    account_id: UUID | None = None,
) -> dict[str, Any]:
    if not files:
        raise HTTPException(status_code=422, detail="Select at least one CSV report.")
    account = _account_or_404(db, user, account_id) if account_id else None
    incoming: list[tuple[ParsedReport, bytes]] = []
    seen_hashes: set[str] = set()
    warnings: list[str] = []
    for upload in files:
        if Path(upload.filename or "").suffix.lower() != ".csv":
            raise HTTPException(
                status_code=415, detail=f"{upload.filename} is not a CSV file."
            )
        content = await upload.read()
        if len(content) > get_settings().max_upload_bytes:
            raise HTTPException(
                status_code=413, detail=f"{upload.filename} exceeds 10 MB."
            )
        report = parse_report(upload.filename or "report.csv", content)
        if report.content_hash in seen_hashes:
            warnings.append(
                f"{report.filename} duplicates another selected file and was skipped."
            )
            continue
        seen_hashes.add(report.content_hash)
        incoming.append((report, content))

    import_session = ImportSession(
        user_id=user.id,
        account_id=account.id if account else None,
        status=ImportStatus.PENDING,
        file_count=0,
    )
    db.add(import_session)
    db.flush()
    storage = _storage()
    reports = []
    for report, content in incoming:
        storage_key = storage.save(import_session.id, report.filename, content)
        import_file = ImportFile(
            import_session_id=import_session.id,
            filename=report.filename,
            detected_report_type=report.report_type.value,
            content_hash=report.content_hash,
            row_count=len(report.rows),
            valid_count=len(report.normalized_rows),
            duplicate_count=exact_duplicate_count(report.rows),
            error_count=len(report.errors),
            status="skipped"
            if report.report_type is ReportType.ORDER_DETAILS_EMPTY
            else ("error" if report.errors else "ready"),
            stored_path=storage_key,
            header_signature=report.header_signature,
        )
        db.add(import_file)
        reports.append(report)
    db.flush()
    preview = build_preview(reports, db, account)
    preview["warnings"] = warnings + preview["warnings"]
    import_session.file_count = len(reports)
    import_session.warning_count = len(preview["warnings"])
    import_session.error_count = len(preview["errors"])
    import_session.status = (
        ImportStatus.PENDING if preview["errors"] else ImportStatus.READY
    )
    import_session.summary_json = {"preview": preview}
    db.commit()
    return {"session_id": str(import_session.id), "status": import_session.status.value, **preview}


@router.get("/imports")
def import_history(db: Db, user: CurrentUser) -> list[dict[str, Any]]:
    sessions = db.scalars(
        select(ImportSession)
        .options(selectinload(ImportSession.files))
        .where(ImportSession.user_id == user.id)
        .order_by(ImportSession.started_at.desc())
    ).all()
    return [
        {
            "id": str(item.id),
            "account_id": str(item.account_id) if item.account_id else None,
            "status": item.status.value,
            "started_at": _timestamp(item.started_at),
            "committed_at": _timestamp(item.committed_at),
            "file_count": item.file_count,
            "warnings": item.warning_count,
            "errors": item.error_count,
            "filenames": [file.filename for file in item.files],
            "report_types": [file.detected_report_type for file in item.files],
            "summary": item.summary_json,
        }
        for item in sessions
    ]


@router.get("/imports/{session_id}")
def import_detail(session_id: UUID, db: Db, user: CurrentUser) -> dict[str, Any]:
    item = _import_session_or_404(db, user, session_id)
    if item.account_id:
        _account_or_404(db, user, item.account_id)
    return {
        "id": str(item.id),
        "status": item.status.value,
        "files": [
            {
                "id": str(file.id),
                "filename": file.filename,
                "type": file.detected_report_type,
                "rows": file.row_count,
                "valid_rows": file.valid_count,
                "duplicate_rows": file.duplicate_count,
                "error_rows": file.error_count,
                "status": file.status,
                "content_hash": file.content_hash,
                "header_signature": file.header_signature,
            }
            for file in item.files
        ],
        "summary": item.summary_json,
    }


@router.post("/imports/{session_id}/commit")
def commit_import_session(session_id: UUID, db: Db, user: CurrentUser) -> dict[str, Any]:
    item = _import_session_or_404(db, user, session_id)
    if item.account_id:
        _account_or_404(db, user, item.account_id)
    try:
        counts = commit_import(db, user, item, _storage())
        db.commit()
    except ImportReportValidationError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=exc.as_detail()) from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"session_id": str(item.id), "status": "committed", "created": counts}


@router.post("/imports/{session_id}/cancel")
def cancel_import(session_id: UUID, db: Db, user: CurrentUser) -> dict[str, str]:
    item = _import_session_or_404(db, user, session_id)
    if item.account_id:
        _account_or_404(db, user, item.account_id)
    if item.status is ImportStatus.COMMITTED:
        raise HTTPException(status_code=409, detail="Committed imports cannot be canceled.")
    item.status = ImportStatus.CANCELED
    db.commit()
    return {"status": "canceled"}


@router.post("/accounts/{account_id}/ledger/reconcile")
def reconcile_account_ledger(
    account_id: UUID, db: Db, user: CurrentUser
) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    report = reconcile_trade_ledger(db, account)
    db.commit()
    return report


@router.get("/trades")
def list_trades(
    db: Db,
    user: CurrentUser,
    account_id: UUID,
    start: date | None = None,
    end: date | None = None,
    search: str | None = None,
    result: str | None = Query(default=None, pattern="^(winner|loser|breakeven)$"),
    side: str | None = Query(default=None, pattern="^(long|short)$"),
    sort: str = Query(default="date", pattern="^(date|pnl|duration|quantity)$"),
    direction: str = Query(default="desc", pattern="^(asc|desc)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    account_zone = ZoneInfo(account.timezone)
    statement = (
        select(Trade)
        .options(selectinload(Trade.tags), selectinload(Trade.journal))
        .where(Trade.account_id == account_id)
    )
    if start:
        statement = statement.where(
            Trade.entry_timestamp
            >= datetime.combine(start, time.min, tzinfo=account_zone).astimezone(
                timezone.utc
            )
        )
    if end:
        statement = statement.where(
            Trade.entry_timestamp
            <= datetime.combine(end, time.max, tzinfo=account_zone).astimezone(
                timezone.utc
            )
        )
    if search:
        statement = statement.where(Trade.symbol.ilike(f"%{search.strip()}%"))
    if result == "winner":
        statement = statement.where(Trade.net_pnl > 0)
    elif result == "loser":
        statement = statement.where(Trade.net_pnl < 0)
    elif result == "breakeven":
        statement = statement.where(Trade.net_pnl == 0)
    if side:
        statement = statement.where(Trade.side == TradeSide(side))
    sort_column = {
        "date": Trade.entry_timestamp,
        "pnl": Trade.net_pnl,
        "duration": Trade.duration_seconds,
        "quantity": Trade.contract_quantity,
    }[sort]
    statement = statement.order_by(
        sort_column.asc() if direction == "asc" else sort_column.desc()
    )
    total = db.scalar(select(func.count()).select_from(statement.subquery())) or 0
    trades = db.scalars(
        statement.offset((page - 1) * page_size).limit(page_size)
    ).all()
    return {"items": [_trade_dict(trade) for trade in trades], "total": total, "page": page}


@router.get("/trades/{trade_id}")
def trade_detail(
    trade_id: UUID,
    db: Db,
    user: CurrentUser,
    date_mode: str = Query(default="trading", pattern="^(trading|calendar)$"),
) -> dict[str, Any]:
    trade = _trade_or_404(db, user, trade_id)
    return _trade_detail_payload(db, user, trade, date_mode=date_mode)


@router.put("/trades/{trade_id}/journal")
def update_trade_journal(
    trade_id: UUID,
    payload: TradeJournalUpdate,
    db: Db,
    user: CurrentUser,
    date_mode: str = Query(default="trading", pattern="^(trading|calendar)$"),
) -> dict[str, Any]:
    trade = _trade_or_404(db, user, trade_id)
    journal_data = payload.model_dump(
        exclude={"tag_ids", "mark_reviewed"}, exclude_unset=True
    )
    journal = trade.journal or TradeJournal(trade_id=trade.id)
    for key, value in journal_data.items():
        setattr(journal, key, value)
    if trade.journal is None:
        db.add(journal)
    if payload.tag_ids is not None:
        trade.tags = list(
            db.scalars(
                select(Tag).where(Tag.user_id == user.id, Tag.id.in_(payload.tag_ids))
            ).all()
        )
    if payload.mark_reviewed is True:
        journal.reviewed_at = datetime.now(timezone.utc)
    elif payload.mark_reviewed is False:
        journal.reviewed_at = None
    db.commit()
    return _trade_detail_payload(
        db, user, _trade_or_404(db, user, trade_id), date_mode=date_mode
    )


@router.get("/trades/{trade_id}/sequence")
def get_trade_sequence(
    trade_id: UUID, db: Db, user: CurrentUser
) -> dict[str, Any] | None:
    trade = _trade_or_404(db, user, trade_id)
    link = db.scalar(
        select(TradeSequenceTrade).where(TradeSequenceTrade.trade_id == trade.id)
    )
    if link is None:
        return None
    sequence = db.get(TradeSequence, link.sequence_id)
    if sequence is None:
        return None
    return _trade_sequence_payload(db, user, sequence)


@router.get("/trades/{trade_id}/sequence-candidates")
def trade_sequence_candidates(
    trade_id: UUID,
    db: Db,
    user: CurrentUser,
    date_mode: str = Query(default="trading", pattern="^(trading|calendar)$"),
) -> dict[str, Any]:
    trade = _trade_or_404(db, user, trade_id)
    account = _account_or_404(db, user, trade.account_id)
    trades = list(
        db.scalars(
            select(Trade)
            .options(selectinload(Trade.tags), selectinload(Trade.journal))
            .where(Trade.account_id == account.id)
            .order_by(Trade.entry_timestamp.asc(), Trade.id.asc())
        ).all()
    )
    fill_dates = fill_trade_date_map(db, [item.id for item in trades]) if date_mode == "trading" else {}
    selected_day = trade_day_for_trade(
        trade, account, mode=date_mode, fill_dates=fill_dates
    )
    candidates = [
        item
        for item in trades
        if trade_day_for_trade(item, account, mode=date_mode, fill_dates=fill_dates)
        == selected_day
    ]
    links = db.execute(
        select(TradeSequenceTrade.trade_id, TradeSequenceTrade.sequence_id).where(
            TradeSequenceTrade.trade_id.in_([item.id for item in candidates])
        )
    ).all() if candidates else []
    sequence_by_trade = {trade_id: sequence_id for trade_id, sequence_id in links}
    return {
        "date": selected_day.isoformat(),
        "date_mode": date_mode,
        "items": [
            {
                **_trade_dict(item),
                "sequence_id": (
                    str(sequence_by_trade[item.id]) if item.id in sequence_by_trade else None
                ),
            }
            for item in candidates
        ],
    }


def _save_trade_sequence(
    db: Session,
    user: User,
    payload: TradeSequenceSave,
    *,
    sequence: TradeSequence | None = None,
) -> TradeSequence:
    account = _account_or_404(db, user, payload.account_id)
    member_ids = list(dict.fromkeys(member.trade_id for member in payload.members))
    if not member_ids:
        raise HTTPException(status_code=422, detail="A trade sequence needs at least one trade.")
    trades = list(
        db.scalars(
            select(Trade).where(
                Trade.account_id == account.id,
                Trade.id.in_(member_ids),
            )
        ).all()
    )
    if len(trades) != len(member_ids):
        raise HTTPException(status_code=404, detail="One or more sequence trades were not found in this account.")

    existing_links = list(
        db.scalars(
            select(TradeSequenceTrade).where(TradeSequenceTrade.trade_id.in_(member_ids))
        ).all()
    )
    for link in existing_links:
        if sequence is None or link.sequence_id != sequence.id:
            raise HTTPException(
                status_code=409,
                detail="One or more selected trades already belong to another trade sequence.",
            )

    if sequence is None:
        sequence = TradeSequence(account_id=account.id)
        db.add(sequence)
        db.flush()
    elif sequence.account_id != account.id:
        raise HTTPException(status_code=409, detail="Trade sequence account cannot be changed.")

    sequence.title = payload.title
    sequence.thesis = payload.thesis
    sequence.shared_context = payload.shared_context
    sequence.lesson_learned = payload.lesson_learned

    note_by_trade = {member.trade_id: member.note for member in payload.members}
    ordered = sorted(trades, key=lambda item: (item.entry_timestamp, str(item.id)))
    db.query(TradeSequenceTrade).filter(
        TradeSequenceTrade.sequence_id == sequence.id
    ).delete(synchronize_session=False)
    db.flush()
    for position, item in enumerate(ordered):
        db.add(
            TradeSequenceTrade(
                sequence_id=sequence.id,
                trade_id=item.id,
                sort_order=position,
                note=note_by_trade.get(item.id),
            )
        )
    db.flush()
    return sequence


@router.post("/trade-sequences", status_code=status.HTTP_201_CREATED)
def create_trade_sequence(
    payload: TradeSequenceSave, db: Db, user: CurrentUser
) -> dict[str, Any]:
    sequence = _save_trade_sequence(db, user, payload)
    db.commit()
    return _trade_sequence_payload(db, user, sequence)


@router.put("/trade-sequences/{sequence_id}")
def update_trade_sequence(
    sequence_id: UUID, payload: TradeSequenceSave, db: Db, user: CurrentUser
) -> dict[str, Any]:
    sequence = db.get(TradeSequence, sequence_id)
    if sequence is None:
        raise HTTPException(status_code=404, detail="Trade sequence not found.")
    _account_or_404(db, user, sequence.account_id)
    sequence = _save_trade_sequence(db, user, payload, sequence=sequence)
    db.commit()
    return _trade_sequence_payload(db, user, sequence)


@router.delete("/trade-sequences/{sequence_id}", status_code=204)
def delete_trade_sequence(
    sequence_id: UUID, db: Db, user: CurrentUser
) -> Response:
    sequence = db.get(TradeSequence, sequence_id)
    if sequence is None:
        raise HTTPException(status_code=404, detail="Trade sequence not found.")
    _account_or_404(db, user, sequence.account_id)
    db.delete(sequence)
    db.commit()
    return Response(status_code=204)


@router.get("/trades/{trade_id}/executions")
def trade_executions(trade_id: UUID, db: Db, user: CurrentUser) -> dict[str, Any]:
    trade = _trade_or_404(db, user, trade_id)
    fills = db.scalars(
        select(Fill).where(Fill.trade_id == trade.id).order_by(Fill.timestamp)
    ).all()
    order_ids = [fill.external_order_id for fill in fills if fill.external_order_id]
    orders = db.scalars(
        select(Order).where(
            Order.account_id == trade.account_id, Order.external_order_id.in_(order_ids)
        )
    ).all()
    return {
        "fills": [
            {
                "id": str(fill.id),
                "external_fill_id": fill.external_fill_id,
                "action": fill.action,
                "quantity": _decimal(fill.quantity),
                "price": _decimal(fill.price),
                "commission": _decimal(fill.commission),
                "timestamp": _timestamp(fill.timestamp),
            }
            for fill in fills
        ],
        "orders": [
            {
                "id": str(order.id),
                "external_order_id": order.external_order_id,
                "type": order.order_type,
                "status": order.status,
                "limit_price": _decimal(order.limit_price),
                "stop_price": _decimal(order.stop_price),
            }
            for order in orders
        ],
    }


@router.get("/journals/daily/{trading_date}")
def get_daily_journal(
    trading_date: date, account_id: UUID, db: Db, user: CurrentUser
) -> dict[str, Any] | None:
    _account_or_404(db, user, account_id)
    journal = db.scalar(
        select(DailyJournal).where(
            DailyJournal.account_id == account_id,
            DailyJournal.trading_date == trading_date,
        )
    )
    return _daily_journal_dict(journal) if journal else None


@router.put("/journals/daily/{trading_date}")
def upsert_daily_journal(
    trading_date: date,
    payload: DailyJournalUpdate,
    account_id: UUID,
    db: Db,
    user: CurrentUser,
) -> dict[str, Any]:
    _account_or_404(db, user, account_id)
    journal = db.scalar(
        select(DailyJournal).where(
            DailyJournal.account_id == account_id,
            DailyJournal.trading_date == trading_date,
        )
    )
    if journal is None:
        journal = DailyJournal(account_id=account_id, trading_date=trading_date)
        db.add(journal)
    for key, value in payload.model_dump(exclude_unset=True).items():
        if key == "allowed_playbook_ids" and value is not None:
            value = [str(item) for item in value]
        setattr(journal, key, value)
    db.commit()
    db.refresh(journal)
    return _daily_journal_dict(journal)


@router.get("/timeline/{trading_date}")
def session_timeline(
    trading_date: date,
    account_id: UUID,
    db: Db,
    user: CurrentUser,
    date_mode: str = Query(default="trading", pattern="^(trading|calendar)$"),
) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    all_trades = list(
        db.scalars(
            select(Trade)
            .options(selectinload(Trade.tags), selectinload(Trade.journal))
            .where(Trade.account_id == account_id)
            .order_by(Trade.entry_timestamp.asc(), Trade.id.asc())
        ).all()
    )
    trades = group_trades_by_day(db, account, all_trades, mode=date_mode).get(
        trading_date, []
    )
    journal = db.scalar(
        select(DailyJournal).where(
            DailyJournal.account_id == account_id,
            DailyJournal.trading_date == trading_date,
        )
    )
    review_statuses = trade_review_statuses(db, user.id, list(trades))
    running = Decimal("0")
    high = Decimal("0")
    low = Decimal("0")
    events = []
    for trade in trades:
        running += trade.net_pnl
        high, low = max(high, running), min(low, running)
        events.append(
            {
                **_trade_dict(trade),
                "running_net_pnl": _decimal(running),
                "review": review_statuses[trade.id],
            }
        )
    total_fees = (
        sum((trade.fees or Decimal("0")) for trade in trades) if trades else Decimal("0")
    )
    account_zone = ZoneInfo(account.timezone)
    if date_mode == "calendar":
        day_start_local = datetime.combine(trading_date, time.min, tzinfo=account_zone)
        day_end_local = datetime.combine(trading_date, time.max, tzinfo=account_zone)
    else:
        # CME equity-index futures trade date: the evening session beginning
        # at 18:00 local account time belongs to the following trading day.
        day_start_local = datetime.combine(
            trading_date - timedelta(days=1), time(hour=18), tzinfo=account_zone
        )
        day_end_local = datetime.combine(
            trading_date, time(hour=17, minute=59, second=59, microsecond=999999), tzinfo=account_zone
        )
    day_start = day_start_local.astimezone(timezone.utc)
    day_end = day_end_local.astimezone(timezone.utc)
    activity = trading_activity_summary(
        db, account, start_at=day_start, end_at=day_end, trades=list(trades)
    )
    return {
        "account": _account_dict(account),
        "trading_date": trading_date.isoformat(),
        "date_mode": date_mode,
        "journal": _daily_journal_dict(journal) if journal else None,
        "trades": events,
        "review": day_review_status(
            journal,
            [review_statuses[trade.id] for trade in trades],
            review_rules(db, user.id),
        ),
        "navigation": _trading_day_navigation(
            db, account, trading_date, date_mode=date_mode
        ),
        "activity": activity,
        "summary": {
            "gross_pnl": _decimal(sum((trade.gross_pnl for trade in trades), Decimal("0"))),
            "fees": (
                _decimal(total_fees)
                if all(trade.fees is not None for trade in trades)
                else None
            ),
            "net_pnl": _decimal(running),
            "trade_count": len(trades),
            "win_rate": _decimal(
                Decimal(sum(trade.net_pnl > 0 for trade in trades)) / Decimal(len(trades)) * 100
            )
            if trades
            else None,
            "high_water_pnl": _decimal(high),
            "low_water_pnl": _decimal(low),
            "best_trade": (
                _trade_dict(max(trades, key=lambda item: item.net_pnl)) if trades else None
            ),
            "worst_trade": (
                _trade_dict(min(trades, key=lambda item: item.net_pnl)) if trades else None
            ),
        },
    }


@router.get("/dashboard")
def dashboard(
    account_id: UUID,
    db: Db,
    user: CurrentUser,
    period: str = Query(default="all", pattern="^(today|week|month|all|custom)$"),
    start: date | None = None,
    end: date | None = None,
) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    all_trades = list(db.scalars(
        select(Trade)
        .options(selectinload(Trade.tags), selectinload(Trade.journal))
        .where(Trade.account_id == account_id)
        .order_by(Trade.entry_timestamp)
    ).all())
    all_journals = list(db.scalars(
        select(DailyJournal).where(DailyJournal.account_id == account_id)
    ).all())
    today = current_day_for_account(account, mode="trading")
    fill_dates = fill_trade_date_map(db, [trade.id for trade in all_trades])
    if period == "today":
        range_start = range_end = today
    elif period == "week":
        range_start = today - timedelta(days=today.weekday())
        range_end = range_start + timedelta(days=6)
    elif period == "month":
        range_start = today.replace(day=1)
        final_day = month_calendar.monthrange(today.year, today.month)[1]
        range_end = date(today.year, today.month, final_day)
    elif period == "custom" and start and end:
        range_start, range_end = start, end
    else:
        range_start = range_end = None
    if range_start and range_end:
        trades = [
            trade
            for trade in all_trades
            if range_start
            <= trade_day_for_trade(
                trade, account, mode="trading", fill_dates=fill_dates
            )
            <= range_end
        ]
        journals = [
            journal
            for journal in all_journals
            if range_start <= journal.trading_date <= range_end
        ]
    else:
        trades = all_trades
        journals = all_journals
    metrics = _metrics(trades)
    balance = resolve_account_balance(db, account)
    dashboard_profile = db.scalar(
        select(PropRuleProfile).where(PropRuleProfile.account_id == account.id)
    )
    running = Decimal("0")
    curve = []
    for trade in trades:
        running += trade.net_pnl
        curve.append({"at": _timestamp(trade.exit_timestamp), "value": _decimal(running)})
    trading_days = {
        trade_day_for_trade(trade, account, mode="trading", fill_dates=fill_dates)
        for trade in trades
    }
    return {
        "account": _account_dict(account, balance, dashboard_profile),
        "balance": _decimal(balance.resolved_current_balance),
        "balance_as_of": (
            balance.broker_snapshot_as_of.isoformat()
            if balance.resolution_method in {"broker_reported_snapshot", "last_observed_broker_cash"}
            and balance.broker_snapshot_as_of
            else balance.imported_balance_as_of.isoformat()
            if balance.resolution_method in {"imported_snapshot", "imported_snapshot_pending_reconciliation"}
            and balance.imported_balance_as_of
            else balance.calculated_balance_as_of.isoformat()
            if balance.calculated_balance_as_of
            else None
        ),
        "balance_resolution": balance.as_dict(),
        "metrics": metrics,
        "equity_curve": curve,
        "recent_trades": [_trade_dict(trade) for trade in reversed(trades[-5:])],
        "journal_completion": {
            "completed": len(journals),
            "trading_days": len(trading_days),
            "percent": round(len(journals) / len(trading_days) * 100)
            if trading_days
            else 0,
        },
        "latest_insight": _latest_insight(trades),
        "period": {
            "value": period,
            "start": range_start.isoformat() if range_start else None,
            "end": range_end.isoformat() if range_end else None,
            "timezone": account.timezone,
        },
    }


@router.get("/calendar")
def calendar_summary(
    account_id: UUID,
    year: int,
    db: Db,
    user: CurrentUser,
    month: int = Query(ge=1, le=12),
    date_mode: str = Query(default="trading", pattern="^(trading|calendar)$"),
) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    _, last_day = month_calendar.monthrange(year, month)
    start, end = date(year, month, 1), date(year, month, last_day)

    # Pull a small boundary cushion because evening-session trades can belong
    # to the following broker trading date. Filtering is done after canonical
    # day assignment so month edges remain correct.
    account_zone = ZoneInfo(account.timezone)
    start_at = datetime.combine(start - timedelta(days=1), time.min, tzinfo=account_zone).astimezone(timezone.utc)
    end_at = datetime.combine(end + timedelta(days=1), time.max, tzinfo=account_zone).astimezone(timezone.utc)
    candidate_trades = list(
        db.scalars(
            select(Trade)
            .where(
                Trade.account_id == account_id,
                Trade.entry_timestamp >= start_at,
                Trade.entry_timestamp <= end_at,
            )
            .order_by(Trade.entry_timestamp.asc(), Trade.id.asc())
        ).all()
    )
    grouped_all = group_trades_by_day(db, account, candidate_trades, mode=date_mode)
    grouped = {day: values for day, values in grouped_all.items() if start <= day <= end}
    trades = [trade for day in sorted(grouped) for trade in grouped[day]]

    journals = {
        item.trading_date
        for item in db.scalars(
            select(DailyJournal).where(
                DailyJournal.account_id == account_id,
                DailyJournal.trading_date.between(start, end),
            )
        ).all()
    }
    days = [
        {
            "date": day.isoformat(),
            "net_pnl": _decimal(sum((trade.net_pnl for trade in values), Decimal("0"))),
            "trade_count": len(values),
            "journaled": day in journals,
        }
        for day, values in sorted(grouped.items())
    ]
    day_totals = [
        sum((trade.net_pnl for trade in values), Decimal("0"))
        for values in grouped.values()
    ]
    return {
        "year": year,
        "month": month,
        "date_mode": date_mode,
        "days": days,
        "summary": {
            **_metrics(trades),
            "trading_days": len(grouped),
            "journaled_days": len(journals & set(grouped)),
            "best_day": _decimal(max(day_totals)) if day_totals else None,
            "worst_day": _decimal(min(day_totals)) if day_totals else None,
        },
    }


@router.get("/analytics")
def analytics(account_id: UUID, db: Db, user: CurrentUser) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    balance_resolution = resolve_account_balance(db, account)
    trades = db.scalars(
        select(Trade)
        .options(selectinload(Trade.tags))
        .where(Trade.account_id == account_id)
        .order_by(Trade.entry_timestamp)
    ).all()
    balances = db.scalars(
        select(DailyBalance)
        .where(DailyBalance.account_id == account_id)
        .order_by(DailyBalance.trade_date)
    ).all()
    balances = latest_balance_revisions(balances)
    account_zone = ZoneInfo(account.timezone)
    fill_dates = fill_trade_date_map(db, [trade.id for trade in trades])
    starting_cash = db.scalar(
        select(func.sum(CashTransaction.delta)).where(
            CashTransaction.account_id == account_id,
            func.lower(CashTransaction.cash_change_type).notin_(
                ["commission", "trade paired"]
            ),
        )
    )
    balance_comparisons = []
    for balance in balances:
        running = sum(
            (
                trade.net_pnl
                for trade in trades
                if trade_day_for_trade(
                    trade, account, mode="trading", fill_dates=fill_dates
                ) <= balance.trade_date
            ),
            Decimal("0"),
        )
        base = (
            account.starting_balance
            if account.starting_balance is not None
            else starting_cash
        )
        calculated = base + running if base is not None else None
        balance_comparisons.append(
            {
                "date": balance.trade_date.isoformat(),
                "amount": _decimal(balance.total_amount),
                "realized_pnl": _decimal(balance.total_realized_pnl),
                "calculated_amount": _decimal(calculated),
                "difference": _decimal(balance.total_amount - calculated)
                if calculated is not None
                else None,
            }
        )
    return {
        "balance_resolution": balance_resolution.as_dict(),
        "metrics": _metrics(trades),
        "by_symbol": _group_performance(trades, lambda trade: trade.root_symbol or trade.symbol),
        "by_weekday": _group_performance(
            trades,
            lambda trade: trade_day_for_trade(
                trade, account, mode="trading", fill_dates=fill_dates
            ).strftime("%A"),
        ),
        "by_hour": _group_performance(
            trades,
            lambda trade: (
                f"{_as_utc(trade.entry_timestamp).astimezone(account_zone).hour:02d}:00"
            ),
        ),
        "by_side": _group_performance(trades, lambda trade: trade.side.value),
        "by_setup": _tag_performance(trades, "setup"),
        "by_mistake": _tag_performance(trades, "mistake"),
        "imported_balances": balance_comparisons,
    }


@router.get("/intelligence/overview")
def intelligence_overview(
    db: Db,
    user: CurrentUser,
    account_ids: Annotated[list[UUID] | None, Query()] = None,
    current_account_id: UUID | None = None,
) -> dict[str, Any]:
    statement = select(TradingAccount).where(TradingAccount.user_id == user.id)
    if account_ids:
        statement = statement.where(TradingAccount.id.in_(account_ids))
    else:
        statement = statement.where(TradingAccount.include_in_learning.is_(True))
    accounts = list(db.scalars(statement.order_by(TradingAccount.created_at)).all())
    if account_ids and len(accounts) != len(set(account_ids)):
        raise HTTPException(status_code=404, detail="One or more learning accounts were not found.")
    if not accounts:
        return build_intelligence_overview([], [], [], current_account_id=current_account_id)
    selected_ids = [account.id for account in accounts]
    trades = list(
        db.scalars(
            select(Trade)
            .where(Trade.account_id.in_(selected_ids))
            .order_by(Trade.account_id, Trade.entry_timestamp)
        ).all()
    )
    journals = list(
        db.scalars(
            select(DailyJournal)
            .where(DailyJournal.account_id.in_(selected_ids))
            .order_by(DailyJournal.account_id, DailyJournal.trading_date)
        ).all()
    )
    if current_account_id is not None and current_account_id not in selected_ids:
        _account_or_404(db, user, current_account_id)
    result = build_intelligence_overview(
        accounts,
        trades,
        journals,
        current_account_id=current_account_id,
    )
    result["decision_evidence"] = summarize_decision_evidence(trade_evidence(db, user.id, trades))
    return result


@router.get("/push/config")
def push_config(user: CurrentUser) -> dict[str, Any]:
    settings = get_settings()
    return {
        "enabled": push_configured(settings),
        "vapid_public_key": settings.vapid_public_key if push_configured(settings) else None,
    }


@router.get("/push/preferences")
def push_preferences(db: Db, user: CurrentUser) -> dict[str, Any]:
    item = db.get(UserPreference, user.id)
    active_subscriptions = db.scalar(
        select(func.count(PushSubscription.id)).where(
            PushSubscription.user_id == user.id,
            PushSubscription.enabled.is_(True),
        )
    ) or 0
    return {
        **merged_push_preferences(item),
        "active_subscriptions": int(active_subscriptions),
    }


@router.put("/push/preferences")
def update_push_preferences(
    payload: PushPreferencesUpdate, db: Db, user: CurrentUser
) -> dict[str, Any]:
    item = db.get(UserPreference, user.id)
    if item is None:
        item = UserPreference(user_id=user.id)
        db.add(item)
    merged = merged_push_preferences(item)
    merged.update(payload.model_dump(exclude_unset=True))
    item.notification_preferences_json = merged
    db.commit()
    active_subscriptions = db.scalar(
        select(func.count(PushSubscription.id)).where(
            PushSubscription.user_id == user.id,
            PushSubscription.enabled.is_(True),
        )
    ) or 0
    return {**merged, "active_subscriptions": int(active_subscriptions)}


@router.post("/push/subscriptions", status_code=status.HTTP_201_CREATED)
def register_push_subscription(
    payload: PushSubscriptionCreate, db: Db, user: CurrentUser
) -> dict[str, Any]:
    settings = get_settings()
    if not push_configured(settings):
        raise HTTPException(status_code=503, detail="Background push is not configured on this deployment.")
    fingerprint = endpoint_hash(payload.endpoint)
    item = db.scalar(
        select(PushSubscription).where(
            PushSubscription.user_id == user.id,
            PushSubscription.subscription_hash == fingerprint,
        )
    )
    if item is None:
        item = PushSubscription(
            user_id=user.id,
            subscription_hash=fingerprint,
            endpoint=payload.endpoint,
            p256dh=payload.keys.p256dh,
            auth=payload.keys.auth,
            user_agent=payload.user_agent,
            device_label=payload.device_label,
        )
        db.add(item)
    else:
        item.endpoint = payload.endpoint
        item.p256dh = payload.keys.p256dh
        item.auth = payload.keys.auth
        item.user_agent = payload.user_agent
        item.device_label = payload.device_label
        item.enabled = True
    item.last_seen_at = datetime.now(timezone.utc)
    preference = db.get(UserPreference, user.id)
    if preference is None:
        preference = UserPreference(user_id=user.id)
        db.add(preference)
    merged = merged_push_preferences(preference)
    merged["enabled"] = True
    preference.notification_preferences_json = merged
    db.commit()
    return {
        "id": str(item.id),
        "enabled": item.enabled,
        "device_label": item.device_label,
        "created_at": _timestamp(item.created_at),
    }


@router.delete("/push/subscriptions", status_code=status.HTTP_204_NO_CONTENT)
def remove_push_subscription(
    payload: PushSubscriptionDelete, db: Db, user: CurrentUser
) -> Response:
    fingerprint = endpoint_hash(payload.endpoint)
    item = db.scalar(
        select(PushSubscription).where(
            PushSubscription.user_id == user.id,
            PushSubscription.subscription_hash == fingerprint,
        )
    )
    if item is not None:
        item.enabled = False
        db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/push/test")
def test_push_notification(db: Db, user: CurrentUser) -> dict[str, Any]:
    settings = get_settings()
    if not push_configured(settings):
        raise HTTPException(status_code=503, detail="Background push is not configured on this deployment.")
    result = send_push_to_user(
        db,
        user.id,
        PushNotice(
            key=f"test:{uuid4()}",
            kind="test",
            title="JournalMe notifications are on",
            body="This device can receive JournalMe reminders even when the app is closed.",
            url="/settings#notifications",
        ),
        settings=settings,
        record_delivery=False,
    )
    if result["sent"] == 0:
        if result.get("subscriptions", 0) == 0:
            raise HTTPException(
                status_code=409,
                detail="No enabled push subscription is registered for this account. Re-enable notifications on this device.",
            )
        failure = (result.get("errors") or [{}])[0]
        status_code = failure.get("status_code")
        error_type = failure.get("error_type") or "delivery error"
        if status_code in {404, 410}:
            detail = "The saved push subscription has expired. Disable and re-enable notifications on this device."
        elif status_code:
            detail = (
                f"This device is subscribed, but the push provider rejected the test "
                f"(HTTP {status_code}, {error_type}). Check the backend log entry beginning "
                f"'Web Push delivery failed' for the provider response."
            )
        else:
            detail = (
                f"This device is subscribed, but JournalMe could not send the test ({error_type}). "
                f"Check the backend log entry beginning 'Web Push delivery failed' for the exact failure."
            )
        raise HTTPException(status_code=409, detail=detail)
    return result


def _broker_connection_or_404(
    db: Session, user: User, connection_id: UUID
) -> BrokerConnection:
    connection = db.scalar(
        select(BrokerConnection).where(
            BrokerConnection.id == connection_id,
            BrokerConnection.user_id == user.id,
            BrokerConnection.connection_type != "research_export",
        )
    )
    if connection is None:
        raise HTTPException(status_code=404, detail="Broker connection not found.")
    return connection


def _broker_connection_dict(connection: BrokerConnection) -> dict[str, Any]:
    return {
        "id": str(connection.id),
        "account_id": str(connection.account_id) if connection.account_id else None,
        "provider": connection.provider,
        "connection_type": connection.connection_type,
        "display_name": connection.display_name,
        "status": connection.status,
        "external_account_id": connection.external_account_id,
        "installation_id": str(connection.installation_id) if connection.installation_id else None,
        "source_namespace": connection.source_namespace,
        "source_account_name": connection.source_account_name,
        "metadata_json": connection.metadata_json,
        "bridge_key_configured": bool(connection.bridge_token_hash),
        "bridge_token_prefix": connection.bridge_token_prefix,
        "bridge_token_created_at": _timestamp(connection.bridge_token_created_at),
        "last_seen_at": _timestamp(connection.last_seen_at),
        "last_sync_at": _timestamp(connection.last_sync_at),
        "created_at": _timestamp(connection.created_at),
        "updated_at": _timestamp(connection.updated_at),
    }


@router.get("/broker-connections")
def list_broker_connections(db: Db, user: CurrentUser) -> list[dict[str, Any]]:
    items = db.scalars(
        select(BrokerConnection)
        .where(BrokerConnection.user_id == user.id, BrokerConnection.connection_type != "research_export")
        .order_by(BrokerConnection.created_at)
    ).all()
    by_id = {item.id: item for item in items}
    connections = []
    for item in items:
        installation = by_id.get(item.installation_id)
        health = bridge_health(
            status=item.status,
            last_seen_at=item.last_seen_at,
            last_sync_at=item.last_sync_at,
            metadata=(installation or item).metadata_json or {},
            source_metadata=(item.metadata_json or {}) if installation else None,
            installation_last_seen_at=installation.last_seen_at if installation else None,
            installation_status=installation.status if installation else None,
        )
        connections.append({**_broker_connection_dict(item), "health": health})
    return connections


@router.post("/broker-connections", status_code=status.HTTP_201_CREATED)
def create_broker_connection(
    payload: BrokerConnectionCreate, db: Db, user: CurrentUser
) -> dict[str, Any]:
    if payload.connection_type == "research_export":
        raise HTTPException(422, "Use WaveRR Research Sync authorization.")
    if payload.connection_type == "bridge_installation" and (
        payload.provider != "ninjatrader"
        or payload.account_id is not None
        or payload.external_account_id is not None
    ):
        raise HTTPException(422, "A NinjaTrader installation cannot be mapped to one account.")
    if payload.account_id is not None:
        _account_or_404(db, user, payload.account_id)
    item = BrokerConnection(user_id=user.id, status="disconnected", **payload.model_dump())
    db.add(item)
    db.commit()
    db.refresh(item)
    return _broker_connection_dict(item)


@router.patch("/broker-connections/{connection_id}")
def update_broker_connection(
    connection_id: UUID,
    payload: BrokerConnectionUpdate,
    db: Db,
    user: CurrentUser,
) -> dict[str, Any]:
    item = _broker_connection_or_404(db, user, connection_id)
    if item.installation_id is not None or item.connection_type == "bridge_installation":
        raise HTTPException(
            409, "Use bridge account mapping and disconnect actions for installation records."
        )
    updates = payload.model_dump(exclude_unset=True)
    if "account_id" in updates and updates["account_id"] is not None:
        _account_or_404(db, user, updates["account_id"])
    if "account_id" in updates and updates["account_id"] != item.account_id:
        has_events = db.scalar(
            select(BrokerExecutionEvent.id)
            .where(
                BrokerExecutionEvent.connection_id == item.id,
            )
            .limit(1)
        )
        if has_events is not None:
            raise HTTPException(409, "A connection with executions cannot be reassigned.")
    for key, value in updates.items():
        setattr(item, key, value)
    if updates.get("status") == "connected":
        item.last_seen_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(item)
    return _broker_connection_dict(item)


@router.post("/broker-connections/{connection_id}/bridge-token")
def create_broker_bridge_token(connection_id: UUID, db: Db, user: CurrentUser) -> dict[str, Any]:
    item = _broker_connection_or_404(db, user, connection_id)
    if (
        item.connection_type not in {"desktop_bridge", "bridge_installation"}
        or item.installation_id
    ):
        raise HTTPException(
            409, "Bridge keys belong to installations or legacy bridge connections."
        )
    if item.status == "removed":
        raise HTTPException(409, "Disconnected connections cannot be re-paired.")
    issued = issue_bridge_token(item)
    item.status = "disconnected"
    metadata = dict(item.metadata_json or {})
    metadata["bridge_version"] = (
        "0.8.0" if item.connection_type == "bridge_installation" else "0.7.1"
    )
    metadata["read_only"] = True
    item.metadata_json = metadata
    db.commit()
    return {
        "connection_id": str(item.id),
        "bridge_token": issued.token,
        "bridge_token_prefix": issued.prefix,
        "created_at": _timestamp(issued.created_at),
    }


@router.delete(
    "/broker-connections/{connection_id}/bridge-token", status_code=status.HTTP_204_NO_CONTENT
)
def delete_broker_bridge_token(connection_id: UUID, db: Db, user: CurrentUser) -> Response:
    item = _broker_connection_or_404(db, user, connection_id)
    revoke_bridge_token(item)
    item.status = "disconnected"
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/broker-connections/{connection_id}/heartbeat")
def broker_connection_heartbeat(connection_id: UUID, db: Db, user: CurrentUser) -> dict[str, Any]:
    item = _broker_connection_or_404(db, user, connection_id)
    if item.connection_type == "bridge_installation" or item.installation_id is not None:
        raise HTTPException(409, "Bridge health is set only by authenticated bridge telemetry.")
    item.status = "connected"
    item.last_seen_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(item)
    return _broker_connection_dict(item)


@router.post("/broker-bridge/heartbeat")
def broker_bridge_heartbeat(
    db: Db,
    connection: BridgeConnectionAuth,
    payload: BrokerBridgeHeartbeat | None = None,
) -> dict[str, Any]:
    if connection.status == "removed":
        raise HTTPException(403, "Bridge installation is disconnected.")
    connection.status = "connected"
    connection.last_seen_at = datetime.now(timezone.utc)
    payload = payload or BrokerBridgeHeartbeat()
    metadata = dict(connection.metadata_json or {})
    metadata["pending_uploads"] = payload.pending_uploads
    metadata["legacy_pending_uploads"] = payload.legacy_pending_uploads
    metadata["last_failure_code"] = payload.last_failure_code
    metadata["last_failure_at"] = _timestamp(payload.last_failure_at)
    if payload.reconciliation_records is not None:
        metadata["reconciliation_records"] = payload.reconciliation_records
    if payload.last_attempted_upload_at is not None:
        metadata["last_attempted_upload_at"] = _timestamp(payload.last_attempted_upload_at)
    connection.metadata_json = metadata
    db.commit()
    db.refresh(connection)
    return {
        "status": "ok",
        "connection_id": str(connection.id),
        "server_time": _timestamp(datetime.now(timezone.utc)),
    }


@router.post("/broker-bridge/execution-batches/start")
def broker_bridge_execution_batch_start(
    payload: BrokerBridgeExecutionBatch,
    db: Db,
    connection: BridgeConnectionAuth,
) -> dict[str, Any]:
    source = _bridge_source_connection(
        db, connection, payload.source_namespace, payload.source_account_name
    )
    if source.account_id is None:
        raise HTTPException(409, "Bridge source is not mapped to a JournalMe account.")
    metadata = dict(source.metadata_json or {})
    active = metadata.get("active_execution_batch") or {}
    completed = metadata.get("last_completed_execution_batch") or {}
    if completed.get("id") == str(payload.batch_id):
        return {
            "status": "complete",
            "connection_id": str(source.id),
            "expected_execution_count": completed["execution_count"],
        }
    expected_ids = set(payload.expected_execution_ids)
    expected_ids.update(active.get("expected_execution_ids") or [])
    metadata["active_execution_batch"] = {
        "id": str(payload.batch_id),
        "expected_execution_ids": sorted(expected_ids),
        "started_at": (
            active.get("started_at")
            if active.get("id") == str(payload.batch_id)
            else _timestamp(datetime.now(timezone.utc))
        ),
    }
    source.metadata_json = metadata
    db.commit()
    return {
        "status": "buffering",
        "connection_id": str(source.id),
        "expected_execution_count": len(expected_ids),
    }


@router.post("/broker-bridge/execution-batches/complete")
def broker_bridge_execution_batch_complete(
    payload: BrokerBridgeExecutionBatch,
    db: Db,
    connection: BridgeConnectionAuth,
) -> dict[str, Any]:
    source = _bridge_source_connection(
        db, connection, payload.source_namespace, payload.source_account_name
    )
    if source.account_id is None:
        raise HTTPException(409, "Bridge source is not mapped to a JournalMe account.")
    metadata = dict(source.metadata_json or {})
    active = metadata.get("active_execution_batch") or {}
    completed = metadata.get("last_completed_execution_batch") or {}
    if completed.get("id") == str(payload.batch_id):
        return {
            "status": "complete",
            "connection_id": str(source.id),
            "execution_count": completed["execution_count"],
            "trade_ids": completed.get("trade_ids", []),
            "completed_at": completed["completed_at"],
        }
    if active.get("id") != str(payload.batch_id):
        raise HTTPException(409, {"code": "replay_batch_inactive", "message": "Execution replay batch is not active."})
    expected_ids = set(active.get("expected_execution_ids") or [])
    expected_ids.update(payload.expected_execution_ids)
    received = db.execute(
        select(BrokerExecutionEvent.external_execution_id, BrokerExecutionEvent.executed_at).where(
            BrokerExecutionEvent.connection_id == source.id,
            BrokerExecutionEvent.account_id == source.account_id,
            BrokerExecutionEvent.external_execution_id.in_(expected_ids),
        )
    ).all() if expected_ids else []
    found_ids = {execution_id for execution_id, _ in received}
    missing_ids = expected_ids - found_ids
    if missing_ids:
        metadata["active_execution_batch"] = {
            **active,
            "expected_execution_ids": sorted(expected_ids),
            "missing_count": len(missing_ids),
        }
        source.metadata_json = metadata
        db.commit()
        raise HTTPException(
            409,
            detail={
                "code": "replay_batch_incomplete",
                "expected_count": len(expected_ids),
                "received_count": len(found_ids),
                "missing_count": len(missing_ids),
            },
        )
    completed_at = datetime.now(timezone.utc)
    metadata.pop("active_execution_batch", None)
    execution_times = [_as_aware_utc(executed_at) for _, executed_at in received]
    source.metadata_json = metadata
    trades = materialize_closed_trades(db, source)
    trade_ids = [str(trade.id) for trade in trades]
    source.metadata_json = {
        **(source.metadata_json or {}),
        "last_completed_execution_batch": {
            "id": str(payload.batch_id),
            "execution_count": len(expected_ids),
            "completed_at": _timestamp(completed_at),
            "first_execution_at": _timestamp(min(execution_times, default=None)),
            "last_execution_at": _timestamp(max(execution_times, default=None)),
            "trade_ids": trade_ids,
        },
    }
    db.commit()
    return {
        "status": "complete",
        "connection_id": str(source.id),
        "execution_count": len(expected_ids),
        "trade_ids": trade_ids,
        "completed_at": _timestamp(completed_at),
    }


def _bridge_source_connection(
    db: Session,
    installation: BrokerConnection,
    source_namespace: str | None,
    source_account_name: str | None,
) -> BrokerConnection:
    if installation.status == "removed":
        raise HTTPException(403, {"code": "source_disconnected", "message": "Bridge installation is disconnected."})
    if installation.connection_type != "bridge_installation":
        db.refresh(installation, with_for_update=True)
        if installation.status == "removed":
            raise HTTPException(403, {"code": "source_disconnected", "message": "Bridge connection is disconnected."})
        if (
            source_account_name
            and installation.external_account_id
            and (source_account_name.casefold() != installation.external_account_id.casefold())
        ):
            raise HTTPException(403, {"code": "source_mismatch", "message": "Source account does not match this legacy connection."})
        return installation
    if not source_namespace or not source_account_name:
        raise HTTPException(422, "Source connection and account identity are required.")
    source = db.scalar(
        select(BrokerConnection).where(
            BrokerConnection.installation_id == installation.id,
            BrokerConnection.source_namespace == source_namespace,
            BrokerConnection.source_account_name == source_account_name,
            BrokerConnection.user_id == installation.user_id,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if source is not None and source.status == "removed":
        raise HTTPException(409, {"code": "source_disconnected", "message": "Source account is disconnected."})
    if source is None or source.account_id is None:
        raise HTTPException(409, {"code": "source_pending", "message": "Source account awaits approval."})
    return source


@router.post("/broker-bridge/discovered-accounts")
def broker_bridge_discover_account(
    payload: BrokerBridgeSourceAccount,
    db: Db,
    connection: BridgeConnectionAuth,
) -> dict[str, Any]:
    if connection.status == "removed":
        raise HTTPException(409, {"code": "source_disconnected", "message": "Bridge installation is disconnected."})
    if connection.connection_type != "bridge_installation":
        source = _bridge_source_connection(db, connection, payload.source_namespace, payload.source_account_name)
        return {"status": source.status, "approved": source.account_id is not None}
    source = db.scalar(
        select(BrokerConnection).where(
            BrokerConnection.installation_id == connection.id,
            BrokerConnection.source_namespace == payload.source_namespace,
            BrokerConnection.source_account_name == payload.source_account_name,
        )
    )
    if source is None:
        source = BrokerConnection(
            user_id=connection.user_id,
            installation_id=connection.id,
            provider="ninjatrader",
            connection_type="desktop_bridge",
            display_name=("NinjaTrader · " + payload.source_account_name)[:160],
            source_namespace=payload.source_namespace,
            source_account_name=payload.source_account_name,
            status="pending",
            metadata_json={"read_only": True},
        )
        db.add(source)
    source.last_seen_at = datetime.now(timezone.utc)
    connection.last_seen_at = source.last_seen_at
    connection.status = "connected"
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # A concurrent discovery may have inserted the same source first.
        source = db.scalar(
            select(BrokerConnection).where(
                BrokerConnection.installation_id == connection.id,
                BrokerConnection.source_namespace == payload.source_namespace,
                BrokerConnection.source_account_name == payload.source_account_name,
            )
        )
        if source is None:
            raise
    return {
        "status": source.status,
        "approved": source.account_id is not None and source.status != "removed",
    }


@router.post("/broker-connections/{connection_id}/authorize-source")
def authorize_bridge_source(
    connection_id: UUID,
    payload: BrokerBridgeSourceMapping,
    db: Db,
    user: CurrentUser,
) -> dict[str, Any]:
    source = _broker_connection_or_404(db, user, connection_id)
    if source.installation_id is None:
        raise HTTPException(409, "Only detected source accounts can be authorized.")
    installation = db.get(BrokerConnection, source.installation_id)
    if installation is None or installation.user_id != user.id or installation.status == "removed":
        raise HTTPException(409, "The bridge installation is disconnected.")
    destination = _account_or_404(db, user, payload.account_id)
    if source.account_id is not None and source.account_id != destination.id:
        raise HTTPException(409, "Disconnect this source before changing its journal account.")
    other = db.scalar(
        select(BrokerConnection).where(
            BrokerConnection.installation_id == source.installation_id,
            BrokerConnection.account_id == destination.id,
            BrokerConnection.id != source.id,
            BrokerConnection.status != "removed",
        )
    )
    if other is not None:
        raise HTTPException(
            409, "This JournalMe account is already mapped to another active source."
        )
    source.account_id = destination.id
    source.status = "disconnected"
    db.commit()
    db.refresh(source)
    return _broker_connection_dict(source)


@router.post("/broker-connections/{connection_id}/disconnect")
def disconnect_broker_connection(connection_id: UUID, db: Db, user: CurrentUser) -> dict[str, Any]:
    item = _broker_connection_or_404(db, user, connection_id)
    if item.connection_type == "bridge_installation":
        revoke_bridge_token(item)
        for source in db.scalars(
            select(BrokerConnection).where(BrokerConnection.installation_id == item.id)
        ):
            source.status = "removed"
    else:
        revoke_bridge_token(item)
    item.status = "removed"
    db.commit()
    db.refresh(item)
    return _broker_connection_dict(item)


@router.post("/broker-bridge/account-snapshot")
def broker_bridge_account_snapshot(
    payload: BrokerBridgeAccountSnapshot,
    db: Db,
    connection: BridgeConnectionAuth,
) -> dict[str, Any]:
    source = _bridge_source_connection(
        db, connection, payload.source_namespace, payload.source_account_name
    )
    if source.account_id is None:
        raise HTTPException(409, "Source account is pending approval or disconnected.")
    now = datetime.now(timezone.utc)
    captured_at = payload.captured_at
    if captured_at.tzinfo is None:
        captured_at = captured_at.replace(tzinfo=timezone.utc)
    if captured_at > now + timedelta(seconds=5):
        raise HTTPException(422, "Balance observation timestamp is in the future.")
    metadata = dict(source.metadata_json or {})
    previous = (metadata.get("account_snapshot") or {}).get("captured_at")
    if previous:
        try:
            previous_at = datetime.fromisoformat(str(previous).replace("Z", "+00:00"))
            if previous_at.tzinfo is None:
                previous_at = previous_at.replace(tzinfo=timezone.utc)
        except ValueError:
            previous_at = None
        if previous_at is not None and captured_at <= previous_at <= now + timedelta(seconds=5):
            return {"status": "ok", "connection_id": str(source.id), "snapshot_updated": False}
    metadata["account_snapshot"] = {
        "captured_at": _timestamp(captured_at),
        "cash_value": _decimal(payload.cash_value),
        "net_liquidation": _decimal(payload.net_liquidation),
        "realized_pnl": _decimal(payload.realized_pnl),
        "unrealized_pnl": _decimal(payload.unrealized_pnl),
    }
    source.metadata_json = metadata
    source.status = "connected"
    source.last_seen_at = now
    db.commit()
    return {"status": "ok", "connection_id": str(source.id), "snapshot_updated": True}


@router.post("/broker-bridge/executions", status_code=status.HTTP_201_CREATED)
def broker_bridge_execution(
    payload: BrokerBridgeExecutionIngest,
    db: Db,
    connection: BridgeConnectionAuth,
) -> dict[str, Any]:
    connection = _bridge_source_connection(
        db, connection, payload.source_namespace, payload.source_account_name
    )
    if connection.account_id is None:
        raise HTTPException(
            status_code=409, detail="Bridge connection is not mapped to a JournalMe account."
        )
    existing = db.scalar(
        select(BrokerExecutionEvent).where(
            BrokerExecutionEvent.connection_id == connection.id,
            BrokerExecutionEvent.external_execution_id == payload.external_execution_id,
        )
    )
    if existing is not None:
        stored_at = _as_aware_utc(existing.executed_at)
        reported_at = _as_aware_utc(payload.executed_at)
        matches_execution = (
            stored_at == reported_at
            and existing.account_id == connection.account_id
            and existing.quantity == payload.quantity
            and existing.price == payload.price
            and existing.currency == payload.currency.upper()
            and (existing.side in {"buy", "long"}) == (payload.side in {"buy", "long"})
            and canonical_contract_key(existing.symbol, stored_at)
            == canonical_contract_key(payload.symbol, reported_at)
        )
        if not matches_execution or (
            payload.commission is not None and existing.commission is not None
            and existing.commission != payload.commission
        ):
            raise HTTPException(409, {
                "code": "execution_conflict",
                "message": "Conflicting execution or commission evidence requires reconciliation.",
            })
        if payload.commission is not None and existing.commission is None:
            existing.commission = payload.commission
            db.flush()
        created_trades = (
            materialize_closed_trades(db, connection, symbol=existing.symbol)
            if existing.ingest_status != "needs_reconciliation"
            else []
        )
        db.commit()
        return {
            "id": str(existing.id),
            "duplicate": True,
            "ingest_status": existing.ingest_status,
            "trade_ids": [str(item.id) for item in created_trades],
        }
    active_batch = (connection.metadata_json or {}).get("active_execution_batch")
    previous_times = db.scalars(
        select(BrokerExecutionEvent.executed_at).where(
            BrokerExecutionEvent.connection_id == connection.id,
            BrokerExecutionEvent.account_id == connection.account_id,
            BrokerExecutionEvent.symbol == payload.symbol,
        )
    ).all()
    latest_seen = max(
        (_as_aware_utc(value) for value in previous_times), default=None
    )
    arrived_out_of_order = bool(
        not active_batch
        and latest_seen is not None
        and _as_aware_utc(payload.executed_at) < latest_seen
    )
    source_payload = dict(payload.source_payload or {})
    if arrived_out_of_order:
        source_payload["ordering_warning"] = (
            "Execution arrived after a newer timestamp; retained for review and excluded from automatic reconstruction."
        )
        metadata = dict(connection.metadata_json or {})
        metadata["last_out_of_order_execution_at"] = _timestamp(datetime.now(timezone.utc))
        connection.metadata_json = metadata
    item = BrokerExecutionEvent(
        user_id=connection.user_id,
        account_id=connection.account_id,
        connection_id=connection.id,
        provider=connection.provider,
        external_execution_id=payload.external_execution_id,
        external_order_id=payload.external_order_id,
        symbol=payload.symbol,
        side=payload.side,
        quantity=payload.quantity,
        price=payload.price,
        commission=payload.commission,
        point_value=payload.point_value,
        currency=payload.currency.upper(),
        executed_at=payload.executed_at,
        ingest_status="needs_reconciliation" if arrived_out_of_order else "received",
        source_payload=source_payload,
    )
    connection.status = "connected"
    connection.last_seen_at = datetime.now(timezone.utc)
    connection.last_sync_at = datetime.now(timezone.utc)
    db.add(item)
    db.flush()
    if arrived_out_of_order:
        candidates = db.scalars(
            select(Trade).where(
                Trade.account_id == connection.account_id,
                Trade.source_quality == "broker_live",
                Trade.entry_timestamp <= payload.executed_at,
                Trade.exit_timestamp >= payload.executed_at,
            ).execution_options(include_excluded_accounting=True)
        ).all()
        for trade in candidates:
            if (trade.source_payload or {}).get("connection_id") != str(connection.id):
                continue
            trade.reconciliation_status = "needs_reconciliation"
            prior_warnings = list((trade.source_payload or {}).get("warnings") or [])
            prior_warnings.append(
                "A late execution arrived inside this trade's time range; verify its boundary against broker replay."
            )
            trade.source_payload = {
                **(trade.source_payload or {}),
                "warnings": list(dict.fromkeys(prior_warnings)),
            }
        created_trades = []
    else:
        created_trades = materialize_closed_trades(db, connection, symbol=payload.symbol)
    db.commit()
    db.refresh(item)
    return {
        "id": str(item.id),
        "duplicate": False,
        "ingest_status": item.ingest_status,
        "trade_ids": [str(trade.id) for trade in created_trades],
    }


@router.post("/broker-executions", status_code=status.HTTP_201_CREATED)
def ingest_broker_execution(
    payload: BrokerExecutionIngest, db: Db, user: CurrentUser
) -> dict[str, Any]:
    connection = _broker_connection_or_404(db, user, payload.connection_id)
    if (
        connection.installation_id is not None
        or connection.connection_type == "bridge_installation"
    ):
        raise HTTPException(409, "Bridge source events require the installation key.")
    account_id = payload.account_id or connection.account_id
    if account_id is not None:
        _account_or_404(db, user, account_id)
    existing = db.scalar(
        select(BrokerExecutionEvent).where(
            BrokerExecutionEvent.connection_id == connection.id,
            BrokerExecutionEvent.external_execution_id == payload.external_execution_id,
        )
    )
    if existing is not None:
        return {
            "id": str(existing.id),
            "duplicate": True,
            "ingest_status": existing.ingest_status,
        }
    item = BrokerExecutionEvent(
        user_id=user.id,
        account_id=account_id,
        connection_id=connection.id,
        provider=connection.provider,
        external_execution_id=payload.external_execution_id,
        external_order_id=payload.external_order_id,
        symbol=payload.symbol,
        side=payload.side,
        quantity=payload.quantity,
        price=payload.price,
        commission=payload.commission,
        point_value=payload.point_value,
        currency=payload.currency.upper(),
        executed_at=payload.executed_at,
        ingest_status="received",
        source_payload=payload.source_payload,
    )
    connection.status = "connected"
    connection.last_seen_at = datetime.now(timezone.utc)
    connection.last_sync_at = datetime.now(timezone.utc)
    db.add(item)
    db.flush()
    created_trades = materialize_closed_trades(db, connection, symbol=payload.symbol)
    db.commit()
    db.refresh(item)
    return {
        "id": str(item.id),
        "duplicate": False,
        "ingest_status": item.ingest_status,
        "trade_ids": [str(trade.id) for trade in created_trades],
    }


@router.get("/broker-executions")
def list_broker_executions(
    db: Db,
    user: CurrentUser,
    account_id: UUID | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict[str, Any]]:
    statement = select(BrokerExecutionEvent).where(BrokerExecutionEvent.user_id == user.id)
    if account_id is not None:
        _account_or_404(db, user, account_id)
        statement = statement.where(BrokerExecutionEvent.account_id == account_id)
    items = db.scalars(
        statement.order_by(BrokerExecutionEvent.executed_at.desc()).limit(limit)
    ).all()
    return [
        {
            "id": str(item.id),
            "account_id": str(item.account_id) if item.account_id else None,
            "connection_id": str(item.connection_id),
            "provider": item.provider,
            "external_execution_id": item.external_execution_id,
            "external_order_id": item.external_order_id,
            "symbol": item.symbol,
            "side": item.side,
            "quantity": _decimal(item.quantity),
            "price": _decimal(item.price),
            "commission": _decimal(item.commission),
            "point_value": _decimal(item.point_value),
            "currency": item.currency,
            "executed_at": _timestamp(item.executed_at),
            "ingest_status": item.ingest_status,
        }
        for item in items
    ]


@router.get("/broker-activity")
def broker_activity(
    account_id: UUID,
    db: Db,
    user: CurrentUser,
    limit: int = Query(default=20, ge=1, le=50),
) -> dict[str, Any]:
    _account_or_404(db, user, account_id)
    connections = list(
        db.scalars(
            select(BrokerConnection)
            .where(
                BrokerConnection.user_id == user.id,
                BrokerConnection.account_id == account_id,
                BrokerConnection.provider == "ninjatrader",
            )
            .order_by(BrokerConnection.created_at)
        ).all()
    )
    events = list(
        db.scalars(
            select(BrokerExecutionEvent)
            .where(
                BrokerExecutionEvent.user_id == user.id,
                BrokerExecutionEvent.account_id == account_id,
                BrokerExecutionEvent.provider == "ninjatrader",
            )
            .order_by(BrokerExecutionEvent.executed_at.desc())
            .limit(limit)
        ).all()
    )

    completed_by_execution: dict[UUID, Trade] = {}
    if events:
        recent_trades = list(
            db.scalars(
                select(Trade)
                .where(Trade.account_id == account_id)
                .order_by(Trade.exit_timestamp.desc())
                .limit(max(100, limit * 4))
            ).all()
        )
        for trade in recent_trades:
            payload = trade.source_payload or {}
            source_connection_id = payload.get("connection_id")
            final_execution_id = payload.get("final_execution_id")
            execution_ids = payload.get("execution_ids")
            if not final_execution_id and not isinstance(execution_ids, list):
                continue
            matching_ids = (
                {str(final_execution_id)}
                if final_execution_id
                else {str(value) for value in execution_ids if value}
            )
            for event in events:
                if event.external_execution_id not in matching_ids:
                    continue
                if source_connection_id and str(event.connection_id) != str(source_connection_id):
                    continue
                delta = _as_aware_utc(event.executed_at) - _as_aware_utc(trade.exit_timestamp)
                if abs(delta.total_seconds()) <= 1.0:
                    completed_by_execution[event.id] = trade

    return {
        "connections": [_broker_connection_dict(item) for item in connections],
        "events": [
            {
                "id": str(item.id),
                "connection_id": str(item.connection_id),
                "provider": item.provider,
                "external_execution_id": item.external_execution_id,
                "external_order_id": item.external_order_id,
                "symbol": item.symbol,
                "root_symbol": root_symbol(item.symbol),
                "side": item.side,
                "quantity": _decimal(item.quantity),
                "price": _decimal(item.price),
                "commission": _decimal(item.commission),
                "currency": item.currency,
                "executed_at": _timestamp(item.executed_at),
                "ingest_status": item.ingest_status,
                "market_position": (item.source_payload or {}).get("market_position"),
                "completed_trade": (
                    _trade_dict(completed_by_execution[item.id])
                    if item.id in completed_by_execution
                    else None
                ),
            }
            for item in events
        ],
    }


@router.get("/broker-reconciliation-diagnostic")
def broker_reconciliation_diagnostic(
    account_id: UUID,
    db: Db,
    user: CurrentUser,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    limit: int = Query(default=500, ge=1, le=2000),
) -> dict[str, Any]:
    """Read-only, account-scoped evidence for investigating execution gaps."""
    _account_or_404(db, user, account_id)
    connections = list(db.scalars(
        select(BrokerConnection).where(
            BrokerConnection.user_id == user.id,
            BrokerConnection.account_id == account_id,
            BrokerConnection.provider == "ninjatrader",
        ).order_by(BrokerConnection.created_at)
    ).all())
    connection_ids = [item.id for item in connections]
    events = list(db.scalars(
        select(BrokerExecutionEvent).where(
            BrokerExecutionEvent.user_id == user.id,
            BrokerExecutionEvent.account_id == account_id,
            BrokerExecutionEvent.provider == "ninjatrader",
            *([BrokerExecutionEvent.executed_at >= start_at] if start_at else []),
            *([BrokerExecutionEvent.executed_at <= end_at] if end_at else []),
        ).order_by(BrokerExecutionEvent.executed_at, BrokerExecutionEvent.created_at)
        .limit(limit)
    ).all())
    trades = list(db.scalars(
        select(Trade).where(Trade.account_id == account_id)
        .order_by(Trade.entry_timestamp)
    ).all())
    trades_by_execution: dict[str, list[Trade]] = defaultdict(list)
    for trade in trades:
        payload = trade.source_payload or {}
        if payload.get("connection_id") not in {str(value) for value in connection_ids}:
            continue
        for execution_id in payload.get("execution_ids") or []:
            trades_by_execution[str(execution_id)].append(trade)

    def redacted(value: str | None) -> str | None:
        if not value:
            return None
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]

    installation_ids = {item.installation_id for item in connections if item.installation_id}
    installations = {
        item.id: item for item in db.scalars(
            select(BrokerConnection).where(
                BrokerConnection.user_id == user.id,
                BrokerConnection.id.in_(installation_ids),
            )
        ).all()
    } if installation_ids else {}
    connection_reports = []
    for item in connections:
        installation = installations.get(item.installation_id)
        metadata = (
            (installation.metadata_json or {})
            if installation
            else (item.metadata_json or {})
        )
        snapshot = (item.metadata_json or {}).get("account_snapshot")
        active_batch = (item.metadata_json or {}).get("active_execution_batch") or {}
        connection_reports.append(
            {
                "connection_id": redacted(str(item.id)),
                "installation_id": (
                    redacted(str(item.installation_id)) if item.installation_id else None
                ),
                "status": item.status,
                "source_namespace": item.source_namespace,
                "source_account_name": item.source_account_name,
                "authorized_account_id": str(item.account_id) if item.account_id else None,
                "last_seen_at": _timestamp(item.last_seen_at),
                "last_sync_at": _timestamp(item.last_sync_at),
                "health": bridge_health(status=item.status, last_seen_at=item.last_seen_at, last_sync_at=item.last_sync_at, metadata=metadata, source_metadata=item.metadata_json if installation else None, installation_last_seen_at=installation.last_seen_at if installation else None, installation_status=installation.status if installation else None),
                "pending_uploads": metadata.get("pending_uploads"),
                "legacy_pending_uploads": metadata.get("legacy_pending_uploads"),
                "last_failure_code": metadata.get("last_failure_code"),
                "last_failure_at": metadata.get("last_failure_at"),
                "last_out_of_order_execution_at": metadata.get(
                    "last_out_of_order_execution_at"
                ),
                "active_replay_batch": (
                    {
                        "batch_ref": redacted(str(active_batch.get("id"))),
                        "expected_execution_count": len(
                            active_batch.get("expected_execution_ids") or []
                        ),
                        "started_at": active_batch.get("started_at"),
                    }
                    if active_batch
                    else None
                ),
                "broker_snapshot": snapshot,
            }
        )
    return {
        "account_id": str(account_id),
        "read_only": True,
        "coverage_assessment": (
            "pending_uploads_or_recent_failure"
            if any(
                (report["pending_uploads"] or 0) > 0
                or (report["legacy_pending_uploads"] or 0) > 0
                or report["health"]["failure_state"] == "UNRESOLVED_OR_UNATTRIBUTED"
                or report["last_out_of_order_execution_at"]
                or report["active_replay_batch"]
                for report in connection_reports
            )
            else "unknown_without_broker_history_replay"
        ),
        "connections": connection_reports,
        "executions": [
            {
                "execution_ref": redacted(item.external_execution_id),
                "order_ref": redacted(item.external_order_id),
                "timestamp": _timestamp(item.executed_at),
                "symbol": item.symbol,
                "side": item.side,
                "quantity": _decimal(item.quantity),
                "price": _decimal(item.price),
                "commission": _decimal(item.commission),
                "ingest_status": item.ingest_status,
                "connection_id": redacted(str(item.connection_id)),
                "mapped_trades": [
                    {
                        "trade_ref": redacted(str(trade.id)),
                        "entry_timestamp": _timestamp(trade.entry_timestamp),
                        "exit_timestamp": _timestamp(trade.exit_timestamp),
                        "quantity": _decimal(trade.contract_quantity),
                        "gross_pnl": _decimal(trade.gross_pnl),
                        "fees": _decimal(trade.fees),
                        "net_pnl": _decimal(trade.net_pnl),
                        "reconciliation_status": trade.reconciliation_status,
                    }
                    for trade in trades_by_execution.get(item.external_execution_id, [])
                ],
            }
            for item in events
        ],
        "execution_count": len(events),
        "truncated": len(events) == limit,
    }


@router.get("/reconciliation-warnings")
def reconciliation_warnings(
    account_id: UUID, db: Db, user: CurrentUser
) -> list[dict[str, Any]]:
    _account_or_404(db, user, account_id)
    trades = db.scalars(
        select(Trade)
        .where(
            Trade.account_id == account_id,
            Trade.reconciliation_status != "reconciled",
        )
        .order_by(Trade.entry_timestamp.desc())
    ).all()
    return [
        {
            "trade_id": str(trade.id),
            "symbol": trade.symbol,
            "entry_timestamp": _timestamp(trade.entry_timestamp),
            "status": trade.reconciliation_status,
            "warnings": trade.source_payload.get("warnings", []),
        }
        for trade in trades
    ]


@router.get("/tags")
def list_tags(db: Db, user: CurrentUser) -> list[dict[str, Any]]:
    seed_default_tags(db, user)
    db.commit()
    tags = db.scalars(
        select(Tag)
        .where(Tag.user_id == user.id, Tag.active.is_(True))
        .order_by(Tag.category, Tag.name)
    ).all()
    return [
        {
            "id": str(tag.id),
            "name": tag.name,
            "category": tag.category.value,
            "display_token": tag.display_token,
        }
        for tag in tags
    ]


@router.post("/tags", status_code=status.HTTP_201_CREATED)
def create_tag(payload: TagCreate, db: Db, user: CurrentUser) -> dict[str, Any]:
    tag = Tag(user_id=user.id, **payload.model_dump())
    db.add(tag)
    db.commit()
    db.refresh(tag)
    return {"id": str(tag.id), "name": tag.name, "category": tag.category.value}


@router.patch("/tags/{tag_id}")
def update_tag(
    tag_id: UUID, payload: TagUpdate, db: Db, user: CurrentUser
) -> dict[str, Any]:
    tag = db.scalar(select(Tag).where(Tag.id == tag_id, Tag.user_id == user.id))
    if tag is None:
        raise HTTPException(status_code=404, detail="Tag not found.")
    for key, value in payload.model_dump(exclude_unset=True).items():
        setattr(tag, key, value)
    db.commit()
    return {
        "id": str(tag.id),
        "name": tag.name,
        "category": tag.category.value,
        "display_token": tag.display_token,
        "active": tag.active,
    }


@router.delete("/tags/{tag_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
def delete_tag(tag_id: UUID, db: Db, user: CurrentUser) -> None:
    tag = db.scalar(select(Tag).where(Tag.id == tag_id, Tag.user_id == user.id))
    if tag is None:
        raise HTTPException(status_code=404, detail="Tag not found.")
    tag.active = False
    db.commit()


@router.post("/attachments", status_code=status.HTTP_201_CREATED)
async def upload_attachment(
    db: Db,
    user: CurrentUser,
    file: Annotated[UploadFile, File()],
    trade_id: UUID | None = None,
    daily_journal_id: UUID | None = None,
    playbook_id: UUID | None = None,
    caption: str | None = None,
) -> dict[str, Any]:
    if sum(bool(item) for item in (trade_id, daily_journal_id, playbook_id)) != 1:
        raise HTTPException(
            status_code=422,
            detail="Choose exactly one trade, daily journal, or playbook.",
        )
    if trade_id:
        _trade_or_404(db, user, trade_id)
    if daily_journal_id:
        _daily_journal_or_404(db, user, daily_journal_id)
    if playbook_id:
        owned_playbook = db.scalar(
            select(Playbook).where(
                Playbook.id == playbook_id,
                Playbook.user_id == user.id,
            )
        )
        if owned_playbook is None:
            raise HTTPException(status_code=404, detail="Playbook not found.")
    if not (file.content_type or "").startswith("image/"):
        raise HTTPException(status_code=415, detail="Attachments must be images.")
    content = await file.read()
    if len(content) > get_settings().max_upload_bytes:
        raise HTTPException(status_code=413, detail="Image exceeds 10 MB.")
    owner_id = trade_id or daily_journal_id or playbook_id
    storage_key = _storage().put(owner_id, file.filename or "screenshot", content)
    attachment = Attachment(
        trade_id=trade_id,
        daily_journal_id=daily_journal_id,
        playbook_id=playbook_id,
        storage_key=storage_key,
        original_filename=Path(file.filename or "screenshot").name,
        mime_type=file.content_type or "application/octet-stream",
        caption=caption,
    )
    db.add(attachment)
    db.commit()
    db.refresh(attachment)
    return {"id": str(attachment.id), "filename": attachment.original_filename, "caption": caption}


@router.get("/trades/{trade_id}/attachments")
def list_trade_attachments(
    trade_id: UUID, db: Db, user: CurrentUser
) -> list[dict[str, Any]]:
    _trade_or_404(db, user, trade_id)
    attachments = db.scalars(
        select(Attachment)
        .where(
            Attachment.trade_id == trade_id,
            ~Attachment.original_filename.like("companion-%"),
        )
        .order_by(Attachment.created_at)
    ).all()
    return [
        {
            "id": str(item.id),
            "filename": item.original_filename,
            "mime_type": item.mime_type,
            "caption": item.caption,
            "content_url": f"{get_settings().api_prefix}/attachments/{item.id}/content",
        }
        for item in attachments
    ]


@router.get("/attachments/{attachment_id}/content")
def attachment_content(
    attachment_id: UUID, db: Db, user: CurrentUser
) -> Response:
    attachment = db.get(Attachment, attachment_id)
    if attachment is None:
        raise HTTPException(status_code=404, detail="Attachment not found.")
    if attachment.trade_id:
        _trade_or_404(db, user, attachment.trade_id)
    elif attachment.daily_journal_id:
        _daily_journal_or_404(db, user, attachment.daily_journal_id)
    elif attachment.playbook_id:
        if db.scalar(
            select(Playbook.id).where(
                Playbook.id == attachment.playbook_id,
                Playbook.user_id == user.id,
            )
        ) is None:
            raise HTTPException(status_code=404, detail="Attachment not found.")
    content = _storage().get(attachment.storage_key)
    return Response(
        content=content,
        media_type=attachment.mime_type,
        headers={
            "Cache-Control": "private, max-age=3600",
        },
    )


@router.delete("/attachments/{attachment_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
def delete_attachment(attachment_id: UUID, db: Db, user: CurrentUser) -> None:
    attachment = db.get(Attachment, attachment_id)
    if attachment is None:
        raise HTTPException(status_code=404, detail="Attachment not found.")
    if attachment.trade_id:
        _trade_or_404(db, user, attachment.trade_id)
    elif attachment.daily_journal_id:
        _daily_journal_or_404(db, user, attachment.daily_journal_id)
    elif attachment.playbook_id:
        if db.scalar(
            select(Playbook.id).where(
                Playbook.id == attachment.playbook_id,
                Playbook.user_id == user.id,
            )
        ) is None:
            raise HTTPException(status_code=404, detail="Attachment not found.")
    _storage().delete(attachment.storage_key)
    db.delete(attachment)
    db.commit()


@router.get("/goals")
def list_goals(account_id: UUID, db: Db, user: CurrentUser) -> list[dict[str, Any]]:
    account = _account_or_404(db, user, account_id)
    goals = db.scalars(select(Goal).where(Goal.account_id == account_id)).all()
    return [
        {
            "id": str(goal.id),
            "period_type": goal.period_type,
            "start_date": goal.start_date.isoformat(),
            "end_date": goal.end_date.isoformat(),
            "target_pnl": _decimal(goal.target_pnl),
            "target_journal_days": goal.target_journal_days,
            "custom_goal_text": goal.custom_goal_text,
            "goal_type": goal.goal_type,
            "target_value": _decimal(goal.target_value),
            "status": goal.status,
            **_goal_progress(db, account, goal),
        }
        for goal in goals
    ]


@router.post("/goals", status_code=status.HTTP_201_CREATED)
def create_goal(payload: GoalCreate, db: Db, user: CurrentUser) -> dict[str, str]:
    _account_or_404(db, user, payload.account_id)
    goal = Goal(**payload.model_dump())
    db.add(goal)
    db.commit()
    return {"id": str(goal.id), "status": goal.status}


@router.patch("/goals/{goal_id}")
def update_goal(
    goal_id: UUID, payload: GoalUpdate, db: Db, user: CurrentUser
) -> dict[str, Any]:
    goal = db.scalar(
        select(Goal)
        .join(TradingAccount)
        .where(Goal.id == goal_id, TradingAccount.user_id == user.id)
    )
    if goal is None:
        raise HTTPException(status_code=404, detail="Goal not found.")
    for key, value in payload.model_dump(exclude_unset=True).items():
        setattr(goal, key, value)
    db.commit()
    return {"id": str(goal.id), "status": goal.status}


@router.delete("/goals/{goal_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
def delete_goal(goal_id: UUID, db: Db, user: CurrentUser) -> None:
    goal = db.scalar(
        select(Goal)
        .join(TradingAccount)
        .where(Goal.id == goal_id, TradingAccount.user_id == user.id)
    )
    if goal is None:
        raise HTTPException(status_code=404, detail="Goal not found.")
    db.delete(goal)
    db.commit()


@router.get("/prop-rules/{account_id}")
def get_prop_rules(
    account_id: UUID, db: Db, user: CurrentUser
) -> dict[str, Any] | None:
    _account_or_404(db, user, account_id)
    profile = db.scalar(
        select(PropRuleProfile).where(PropRuleProfile.account_id == account_id)
    )
    if profile is None:
        return None
    version = latest_profile_version(db, profile.id)
    return {
        "id": str(profile.id),
        "firm_name": profile.firm_name,
        "account_label": profile.account_label,
        "profile_account_type": profile.profile_account_type,
        "starting_balance": _decimal(profile.starting_balance),
        "profit_target": _decimal(profile.profit_target),
        "max_loss": _decimal(profile.max_loss),
        "daily_loss_limit": _decimal(profile.daily_loss_limit),
        "consistency_percent": _decimal(profile.consistency_percent),
        "drawdown_type": profile.drawdown_type,
        "drawdown_amount": _decimal(profile.drawdown_amount),
        "drawdown_lock_behavior": profile.drawdown_lock_behavior,
        "payout_buffer": _decimal(profile.payout_buffer),
        "minimum_trading_days": profile.minimum_trading_days,
        "qualifying_profit_days_required": profile.qualifying_profit_days_required,
        "minimum_profit_per_qualifying_day": _decimal(
            profile.minimum_profit_per_qualifying_day
        ),
        "payout_cycle_net_profit_required": profile.payout_cycle_net_profit_required,
        "minimum_payout": _decimal(profile.minimum_payout),
        "payout_profit_percentage": _decimal(profile.payout_profit_percentage),
        "maximum_payout": _decimal(profile.maximum_payout),
        "maximum_payout_count": profile.maximum_payout_count,
        "profit_split_trader_percent": _decimal(
            profile.profit_split_trader_percent
        ),
        "profit_split_firm_percent": _decimal(profile.profit_split_firm_percent),
        "no_fixed_payout_window": profile.no_fixed_payout_window,
        "payout_cycle_start_date": (
            profile.payout_cycle_start_date.isoformat()
            if profile.payout_cycle_start_date
            else None
        ),
        "qualifying_days_since_last_payout": (
            profile.qualifying_days_since_last_payout
        ),
        "payouts_completed": profile.payouts_completed,
        "preset_key": profile.preset_key,
        "effective_date": (
            profile.effective_date.isoformat() if profile.effective_date else None
        ),
        "source_note": profile.source_note,
        "version": (
            {
                "id": str(version.id),
                "version_number": version.version_number,
                "effective_date": version.effective_date.isoformat(),
                "source_note": version.source_note,
            }
            if version
            else None
        ),
        "scaling_tiers": (
            [
                {
                    "lower_profit_bound": _decimal(item.lower_profit_bound),
                    "upper_profit_bound": _decimal(item.upper_profit_bound),
                    "max_mini_contracts": item.max_mini_contracts,
                    "max_micro_contracts": item.max_micro_contracts,
                }
                for item in version.scaling_tiers
            ]
            if version
            else []
        ),
        "rules_enabled_json": profile.rules_enabled_json,
        "enabled": profile.enabled,
        "configuration_state": profile.configuration_state,
        "evaluation_drawdown_choice": profile.evaluation_drawdown_choice,
        "daily_loss_limit_enabled": profile.daily_loss_limit_enabled,
        "daily_loss_limit_amount": _decimal(profile.daily_loss_limit_amount),
        "initial_trail_balance": _decimal(profile.initial_trail_balance),
        "locked_mll_balance": _decimal(profile.locked_mll_balance),
        "payout_buffer_balance_threshold": _decimal(
            profile.payout_buffer_balance_threshold
        ),
        "max_daily_simulated_profit": _decimal(
            profile.max_daily_simulated_profit
        ),
        "news_restriction_note": profile.news_restriction_note,
        "live_transition_note": profile.live_transition_note,
        "purchase_configuration": profile.purchase_configuration_json,
    }


@router.put("/prop-rules/{account_id}")
def upsert_prop_rules(
    account_id: UUID, payload: PropRuleUpdate, db: Db, user: CurrentUser
) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    profile = db.scalar(
        select(PropRuleProfile).where(PropRuleProfile.account_id == account_id)
    )
    values = payload.model_dump(
        exclude={"scaling_tiers"},
        exclude_unset=True,
    )
    if profile is None:
        profile = PropRuleProfile(account_id=account_id, **values)
        db.add(profile)
    else:
        for key, value in values.items():
            setattr(profile, key, value)
    db.flush()
    version = create_profile_version(db, profile, payload.scaling_tiers)
    earliest = db.scalar(
        select(func.min(Trade.entry_timestamp)).where(Trade.account_id == account.id)
    )
    fallback_start = (
        _as_utc(earliest).astimezone(ZoneInfo(account.timezone)).date()
        if earliest
        else date.today()
    )
    ensure_open_cycle(db, account, profile, version, fallback_start)
    db.commit()
    return {
        "id": str(profile.id),
        "enabled": profile.enabled,
        "version_number": version.version_number,
    }


@router.post("/prop-rules/{account_id}/preset/lucidflex-funded-50k")
def apply_lucidflex_funded_50k_preset(
    account_id: UUID, db: Db, user: CurrentUser
) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    earliest = db.scalar(
        select(func.min(Trade.entry_timestamp)).where(
            Trade.account_id == account.id
        )
    )
    cycle_start = (
        _as_utc(earliest).astimezone(ZoneInfo(account.timezone)).date()
        if earliest
        else date.today()
    )
    values, tiers = lucidflex_funded_50k_preset(cycle_start)
    profile = db.scalar(
        select(PropRuleProfile).where(PropRuleProfile.account_id == account_id)
    )
    if profile is None:
        profile = PropRuleProfile(account_id=account_id, **values)
        db.add(profile)
    else:
        for key, value in values.items():
            setattr(profile, key, value)
    db.flush()
    version = create_profile_version(db, profile, tiers)
    ensure_open_cycle(db, account, profile, version, cycle_start)
    db.commit()
    return {
        "id": str(profile.id),
        "preset_key": profile.preset_key,
        "version_number": version.version_number,
    }


@router.get("/prop-presets")
def prop_preset_catalog(db: Db, user: CurrentUser) -> list[dict[str, Any]]:
    del user
    return list_preset_catalog(db)


@router.post("/prop-rules/{account_id}/apply-preset")
def apply_account_prop_preset(
    account_id: UUID,
    payload: PropPresetApply,
    db: Db,
    user: CurrentUser,
) -> dict[str, Any]:
    account = _account_or_404(db, user, account_id)
    try:
        profile, version, created = apply_preset(db, account, payload)
    except PresetReplacementRequired as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PresetConfigurationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return {
        "id": str(profile.id),
        "preset_key": profile.preset_key,
        "configuration_state": profile.configuration_state,
        "version_number": version.version_number,
        "created_version": created,
    }


@router.get("/prop-rules/{account_id}/versions")
def list_prop_rule_versions(
    account_id: UUID, db: Db, user: CurrentUser
) -> list[dict[str, Any]]:
    _account_or_404(db, user, account_id)
    profile = db.scalar(
        select(PropRuleProfile).where(PropRuleProfile.account_id == account_id)
    )
    if profile is None:
        return []
    versions = db.scalars(
        select(PropRuleProfileVersion)
        .options(selectinload(PropRuleProfileVersion.scaling_tiers))
        .where(PropRuleProfileVersion.profile_id == profile.id)
        .order_by(PropRuleProfileVersion.version_number.desc())
    ).all()
    return [
        {
            "id": str(item.id),
            "version_number": item.version_number,
            "effective_date": item.effective_date.isoformat(),
            "source_note": item.source_note,
            "rules": item.rules_json,
            "scaling_tiers": [
                {
                    "lower_profit_bound": _decimal(tier.lower_profit_bound),
                    "upper_profit_bound": _decimal(tier.upper_profit_bound),
                    "max_mini_contracts": tier.max_mini_contracts,
                    "max_micro_contracts": tier.max_micro_contracts,
                }
                for tier in item.scaling_tiers
            ],
        }
        for item in versions
    ]


@router.delete("/prop-rules/{account_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
def delete_prop_rules(account_id: UUID, db: Db, user: CurrentUser) -> None:
    _account_or_404(db, user, account_id)
    profile = db.scalar(
        select(PropRuleProfile).where(PropRuleProfile.account_id == account_id)
    )
    if profile is None:
        raise HTTPException(status_code=404, detail="Prop rule profile not found.")
    db.delete(profile)
    db.commit()


def _daily_journal_dict(journal: DailyJournal) -> dict[str, Any]:
    return {
        column.name: (
            _decimal(value)
            if isinstance(value := getattr(journal, column.name), Decimal)
            else _timestamp(value)
            if isinstance(value, datetime)
            else value.isoformat()
            if isinstance(value, date)
            else str(value)
            if isinstance(value, UUID)
            else value
        )
        for column in DailyJournal.__table__.columns
    }


def _trading_day_navigation(
    db: Session,
    account: TradingAccount,
    current: date,
    *,
    date_mode: str = "trading",
) -> dict[str, str | None]:
    trades = list(
        db.scalars(
            select(Trade)
            .where(Trade.account_id == account.id)
            .order_by(Trade.entry_timestamp.asc())
        ).all()
    )
    grouped = group_trades_by_day(db, account, trades, mode=date_mode)
    journal_dates = set(
        db.scalars(
            select(DailyJournal.trading_date).where(DailyJournal.account_id == account.id)
        ).all()
    )
    dates = sorted(set(grouped) | journal_dates)
    previous = max((value for value in dates if value < current), default=None)
    following = min((value for value in dates if value > current), default=None)
    return {
        "previous": previous.isoformat() if previous else None,
        "next": following.isoformat() if following else None,
    }


def _metrics(trades: list[Trade]) -> dict[str, Any]:
    if not trades:
        return {
            "net_pnl": "0",
            "win_rate": None,
            "profit_factor": None,
            "average_winner": None,
            "average_loser": None,
            "average_win_loss_ratio": None,
            "largest_gain": None,
            "largest_loss": None,
            "expectancy": None,
            "total_trades": 0,
        }
    winners = [trade.net_pnl for trade in trades if trade.net_pnl > 0]
    losers = [trade.net_pnl for trade in trades if trade.net_pnl < 0]
    gross_wins = sum(winners, Decimal("0"))
    gross_losses = abs(sum(losers, Decimal("0")))
    average_winner = gross_wins / len(winners) if winners else None
    average_loser = sum(losers, Decimal("0")) / len(losers) if losers else None
    net = sum((trade.net_pnl for trade in trades), Decimal("0"))
    return {
        "net_pnl": _decimal(net),
        "win_rate": _decimal(Decimal(len(winners)) / Decimal(len(trades)) * 100),
        "profit_factor": _decimal(gross_wins / gross_losses) if gross_losses else None,
        "average_winner": _decimal(average_winner),
        "average_loser": _decimal(average_loser),
        "average_win_loss_ratio": _decimal(
            average_winner / abs(average_loser)
        )
        if average_winner is not None and average_loser
        else None,
        "largest_gain": _decimal(max(winners)) if winners else None,
        "largest_loss": _decimal(min(losers)) if losers else None,
        "expectancy": _decimal(net / len(trades)),
        "total_trades": len(trades),
    }


def _group_performance(trades: list[Trade], key):
    grouped: dict[str, list[Trade]] = defaultdict(list)
    for trade in trades:
        grouped[str(key(trade))].append(trade)
    return [
        {"label": label, **_metrics(values)}
        for label, values in sorted(grouped.items(), key=lambda item: item[0])
    ]


def _tag_performance(trades: list[Trade], category: str):
    grouped: dict[str, list[Trade]] = defaultdict(list)
    for trade in trades:
        for tag in trade.tags:
            if tag.category.value == category:
                grouped[tag.name].append(trade)
    return [{"label": label, **_metrics(values)} for label, values in sorted(grouped.items())]


def _latest_insight(trades: list[Trade]) -> str | None:
    if len(trades) < 3:
        return None
    recent = trades[-3:]
    total = sum((trade.net_pnl for trade in recent), Decimal("0"))
    if total < 0:
        return (
            "Your last three imported trades were net negative. "
            "Review the session before the next open."
        )
    return "Your last three imported trades were net positive. Capture what stayed repeatable."


def _goal_progress(
    db: Session, account: TradingAccount, goal: Goal
) -> dict[str, Any]:
    zone = ZoneInfo(account.timezone)
    start_at = datetime.combine(goal.start_date, time.min, tzinfo=zone).astimezone(
        timezone.utc
    )
    end_at = datetime.combine(goal.end_date, time.max, tzinfo=zone).astimezone(
        timezone.utc
    )
    trades = list(
        db.scalars(
            select(Trade)
            .options(selectinload(Trade.journal), selectinload(Trade.tags))
            .where(
                Trade.account_id == account.id,
                Trade.entry_timestamp >= start_at,
                Trade.entry_timestamp <= end_at,
            )
        ).all()
    )
    target = goal.target_value or goal.target_pnl
    current: Decimal | int | None
    lower_is_better = goal.goal_type in {
        "max_daily_loss",
        "max_weekly_loss",
        "max_trades_per_day",
        "mistake_reduction",
    }
    if goal.goal_type == "journal_completion":
        journaled = db.scalar(
            select(func.count())
            .select_from(DailyJournal)
            .where(
                DailyJournal.account_id == account.id,
                DailyJournal.trading_date >= goal.start_date,
                DailyJournal.trading_date <= goal.end_date,
                DailyJournal.reflection.is_not(None),
            )
        ) or 0
        current = journaled
        target = target or (
            Decimal(goal.target_journal_days) if goal.target_journal_days else None
        )
    elif goal.goal_type == "a_grade_trades":
        current = sum(
            bool(item.journal and item.journal.trade_grade in {"A+", "A"})
            for item in trades
        )
    elif goal.goal_type == "plan_adherence":
        answered = [
            item.journal.followed_plan
            for item in trades
            if item.journal and item.journal.followed_plan is not None
        ]
        current = (
            Decimal(sum(answered)) / Decimal(len(answered)) * 100
            if answered
            else Decimal("0")
        )
    elif goal.goal_type == "max_trades_per_day":
        counts: dict[date, int] = defaultdict(int)
        for item in trades:
            counts[_as_utc(item.entry_timestamp).astimezone(zone).date()] += 1
        current = max(counts.values(), default=0)
    elif goal.goal_type == "mistake_reduction":
        current = sum(
            any(tag.category.value == "mistake" for tag in item.tags) for item in trades
        )
    elif goal.goal_type in {"max_daily_loss", "max_weekly_loss"}:
        current = abs(min((item.net_pnl for item in trades), default=Decimal("0")))
    else:
        current = sum((item.net_pnl for item in trades), Decimal("0"))
    numeric_current = Decimal(current) if current is not None else None
    progress = (
        min(round(numeric_current / target * 100), 100)
        if numeric_current is not None and target and target != 0 and not lower_is_better
        else 100
        if numeric_current is not None and target and lower_is_better and numeric_current <= target
        else 0
    )
    on_track = (
        numeric_current <= target
        if lower_is_better and numeric_current is not None and target is not None
        else numeric_current >= target
        if numeric_current is not None and target is not None
        else None
    )
    return {
        "current_value": _decimal(numeric_current),
        "effective_target": _decimal(target),
        "progress_percent": progress,
        "on_track": on_track,
    }
