from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain import TradeSide
from app.models import BrokerConnection, BrokerExecutionEvent, Trade, TradingAccount
from app.services.capture_matching import reconcile_unmatched_captures
from app.services.instrument_identity import canonical_contract_key, root_symbol


@dataclass(frozen=True)
class ExecutionSlice:
    event: BrokerExecutionEvent
    quantity: Decimal
    role: str  # "open" or "close"


@dataclass(frozen=True)
class CompletedRoundTrip:
    slices: tuple[ExecutionSlice, ...]
    symbol: str
    side: TradeSide
    quantity: Decimal
    entry_price: Decimal
    exit_price: Decimal
    gross_pnl: Decimal
    fees: Decimal | None
    net_pnl: Decimal
    entry_timestamp: datetime
    exit_timestamp: datetime
    point_value: Decimal
    currency: str


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)



def _side_sign(side: str) -> int:
    normalized = side.lower()
    if normalized in {"buy", "long"}:
        return 1
    if normalized in {"sell", "short"}:
        return -1
    raise ValueError(f"Unsupported execution side: {side}")


def _weighted_price(slices: Iterable[ExecutionSlice], role: str) -> Decimal:
    selected = [item for item in slices if item.role == role]
    quantity = sum((item.quantity for item in selected), Decimal("0"))
    if quantity <= 0:
        return Decimal("0")
    return sum((item.quantity * item.event.price for item in selected), Decimal("0")) / quantity


def _allocated_commission(event: BrokerExecutionEvent, quantity: Decimal) -> Decimal | None:
    if event.commission is None or event.quantity <= 0:
        return None
    return event.commission * quantity / event.quantity


def reconstruct_round_trips(events: list[BrokerExecutionEvent]) -> list[CompletedRoundTrip]:
    """Reconstruct flat-to-flat trades, including partial exits and position reversals."""
    ordered = sorted(events, key=lambda item: (_as_utc(item.executed_at), item.created_at, str(item.id)))
    completed: list[CompletedRoundTrip] = []
    position = Decimal("0")
    active_side = 0
    active_slices: list[ExecutionSlice] = []
    realized = Decimal("0")
    lots: list[list[object]] = []  # [qty, price, event]
    active_point_value: Decimal | None = None
    active_currency = "USD"

    def finalize() -> None:
        nonlocal active_slices, realized, lots, active_side, active_point_value, active_currency
        if not active_slices or active_point_value is None:
            active_slices = []
            realized = Decimal("0")
            lots = []
            active_side = 0
            active_point_value = None
            active_currency = "USD"
            return
        open_slices = [item for item in active_slices if item.role == "open"]
        close_slices = [item for item in active_slices if item.role == "close"]
        opened = sum((item.quantity for item in open_slices), Decimal("0"))
        closed = sum((item.quantity for item in close_slices), Decimal("0"))
        if opened <= 0 or closed <= 0 or opened != closed:
            return
        commissions = [_allocated_commission(item.event, item.quantity) for item in active_slices]
        fees = (
            sum((value or Decimal("0") for value in commissions), Decimal("0"))
            if all(value is not None for value in commissions)
            else None
        )
        entry_ts = min(_as_utc(item.event.executed_at) for item in open_slices)
        exit_ts = max(_as_utc(item.event.executed_at) for item in close_slices)
        trade_side = TradeSide.LONG if _side_sign(open_slices[0].event.side) > 0 else TradeSide.SHORT
        completed.append(
            CompletedRoundTrip(
                slices=tuple(active_slices),
                symbol=open_slices[0].event.symbol,
                side=trade_side,
                quantity=opened,
                entry_price=_weighted_price(active_slices, "open"),
                exit_price=_weighted_price(active_slices, "close"),
                gross_pnl=realized,
                fees=fees,
                net_pnl=realized - fees if fees is not None else realized,
                entry_timestamp=entry_ts,
                exit_timestamp=exit_ts,
                point_value=active_point_value,
                currency=active_currency,
            )
        )
        active_slices = []
        realized = Decimal("0")
        lots = []
        active_side = 0
        active_point_value = None
        active_currency = "USD"

    for event in ordered:
        qty_remaining = Decimal(event.quantity)
        event_side = _side_sign(event.side)
        point_value = Decimal(event.point_value) if event.point_value is not None else None
        while qty_remaining > 0:
            if position == 0:
                active_side = event_side
                active_point_value = point_value
                active_currency = event.currency or "USD"
                lots = [[qty_remaining, Decimal(event.price), event]]
                active_slices.append(ExecutionSlice(event, qty_remaining, "open"))
                position = Decimal(event_side) * qty_remaining
                qty_remaining = Decimal("0")
                continue

            position_side = 1 if position > 0 else -1
            if event_side == position_side:
                if point_value is not None and active_point_value is None:
                    active_point_value = point_value
                lots.append([qty_remaining, Decimal(event.price), event])
                active_slices.append(ExecutionSlice(event, qty_remaining, "open"))
                position += Decimal(event_side) * qty_remaining
                qty_remaining = Decimal("0")
                continue

            close_qty = min(abs(position), qty_remaining)
            active_slices.append(ExecutionSlice(event, close_qty, "close"))
            to_match = close_qty
            while to_match > 0 and lots:
                lot_qty = Decimal(lots[0][0])
                lot_price = Decimal(lots[0][1])
                matched = min(lot_qty, to_match)
                pv = active_point_value or point_value
                if pv is None:
                    return completed
                if position_side > 0:
                    realized += (Decimal(event.price) - lot_price) * matched * pv
                else:
                    realized += (lot_price - Decimal(event.price)) * matched * pv
                lot_qty -= matched
                to_match -= matched
                if lot_qty == 0:
                    lots.pop(0)
                else:
                    lots[0][0] = lot_qty

            position += Decimal(event_side) * close_qty
            qty_remaining -= close_qty
            if position == 0:
                finalize()
                # If the same execution reverses beyond flat, the remaining quantity opens a new trade.
                continue

    return completed


def _fingerprint(connection: BrokerConnection, trip: CompletedRoundTrip) -> str:
    parts = []
    for item in trip.slices:
        parts.append(
            f"{item.event.external_execution_id}:{item.role}:{item.quantity.normalize()}"
        )
    source = f"broker-live|{connection.id}|" + "|".join(parts)
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _event_source_mismatch(event: BrokerExecutionEvent, account: TradingAccount) -> bool:
    """Never materialize a recorded execution from a different broker account."""
    payload = event.source_payload or {}
    source_name = payload.get("ninjatrader_account")
    expected = account.external_account_id
    return bool(source_name and expected and str(source_name).strip().casefold() != expected.strip().casefold())


def _trip_allocation_rows(trip: CompletedRoundTrip) -> list[dict[str, str]]:
    return [
        {
            "execution_id": item.event.external_execution_id,
            "role": item.role,
            "quantity": str(item.quantity),
        }
        for item in trip.slices
    ]


def _trip_overlaps_persisted(
    trip: CompletedRoundTrip,
    existing_trades: list[Trade],
    connection: BrokerConnection,
) -> bool:
    """Fail closed on duplicate execution consumption across saved round trips.

    A reversing execution may legitimately be split across a closing trip and an
    opening trip. New trade records carry allocated quantities so we can prove
    that those disjoint slices stay within the original fill quantity. Old
    records without allocation detail are ambiguous and require reconciliation.
    """
    proposed: dict[str, Decimal] = {}
    source_qty: dict[str, Decimal] = {}
    for item in trip.slices:
        execution_id = item.event.external_execution_id
        proposed[execution_id] = proposed.get(execution_id, Decimal("0")) + item.quantity
        source_qty[execution_id] = Decimal(item.event.quantity)

    already_consumed: dict[str, Decimal] = {}
    for trade in existing_trades:
        payload = trade.source_payload or {}
        if payload.get("connection_id") != str(connection.id):
            continue
        ids = set(payload.get("execution_ids") or [])
        overlapping = ids.intersection(proposed)
        if not overlapping:
            continue
        rows = payload.get("execution_allocations")
        if not isinstance(rows, list):
            return True  # Original record's allocation is not auditable.
        for row in rows:
            if not isinstance(row, dict):
                return True
            eid = row.get("execution_id")
            if eid not in overlapping:
                continue
            try:
                qty = Decimal(str(row["quantity"]))
            except (KeyError, ValueError, TypeError):
                return True
            if qty <= 0:
                return True
            already_consumed[eid] = already_consumed.get(eid, Decimal("0")) + qty
        if any(eid not in {row.get("execution_id") for row in rows} for eid in overlapping):
            return True
    return any(
        quantity + already_consumed.get(execution_id, Decimal("0")) > source_qty[execution_id]
        for execution_id, quantity in proposed.items()
    )


def materialize_closed_trades(
    db: Session,
    connection: BrokerConnection,
    *,
    symbol: str | None = None,
    execution_ids: set[str] | None = None,
) -> list[Trade]:
    if connection.account_id is None:
        return []
    account = db.get(TradingAccount, connection.account_id)
    if account is None:
        return []
    if (connection.metadata_json or {}).get("active_execution_batch"):
        # Do not interpret an interim position-flat observation as a completed
        # trade while an account-scoped NinjaTrader replay is still uploading.
        return []
    statement = select(BrokerExecutionEvent).where(
        BrokerExecutionEvent.connection_id == connection.id,
        BrokerExecutionEvent.account_id == connection.account_id,
    )
    events = list(db.scalars(statement.order_by(BrokerExecutionEvent.executed_at, BrokerExecutionEvent.created_at)).all())
    if execution_ids is not None:
        events = [event for event in events if event.external_execution_id in execution_ids]
    if symbol:
        requested_contract = canonical_contract_key(symbol)
        events = [
            event
            for event in events
            if canonical_contract_key(event.symbol, event.executed_at) == requested_contract
        ]
    if not events:
        return []
    if any(_event_source_mismatch(event, account) for event in events):
        # Quarantine materialization for this account/connection: filtering the
        # wrong-account executions would leave an untrustworthy position path.
        for event in events:
            if _event_source_mismatch(event, account):
                event.ingest_status = "needs_reconciliation"
        return []

    existing_broker_trades = list(db.scalars(
        select(Trade).where(
            Trade.account_id == connection.account_id,
            Trade.source_quality == "broker_live",
        ).execution_options(include_excluded_accounting=True)
    ).all())
    by_symbol: dict[str, list[BrokerExecutionEvent]] = {}
    for event in events:
        contract_key = canonical_contract_key(event.symbol, event.executed_at)
        by_symbol.setdefault(contract_key, []).append(event)

    created: list[Trade] = []
    used_event_ids: set[UUID] = set()
    for symbol_events in by_symbol.values():
        for trip in reconstruct_round_trips(symbol_events):
            fingerprint = _fingerprint(connection, trip)
            existing = db.scalar(
                select(Trade).where(
                    Trade.account_id == connection.account_id,
                    Trade.duplicate_fingerprint == fingerprint,
                ).execution_options(include_excluded_accounting=True)
            )
            if existing is not None:
                if (
                    existing.accounting_status == "included"
                    and existing.reconciliation_status == "live_fees_pending"
                    and existing.fees is None
                    and trip.fees is not None
                    and existing.gross_pnl == trip.gross_pnl
                ):
                    existing.fees = trip.fees
                    existing.net_pnl = existing.gross_pnl - trip.fees
                    existing.reconciliation_status = "live_stream_unverified"
                    payload = dict(existing.source_payload or {})
                    payload["warnings"] = [
                        warning for warning in payload.get("warnings", [])
                        if not warning.startswith("Commission/fees were unavailable")
                    ]
                    existing.source_payload = payload
                used_event_ids.update(item.event.id for item in trip.slices)
                continue
            if _trip_overlaps_persisted(trip, existing_broker_trades, connection):
                # Keep raw broker executions, but never add another balance-
                # affecting trade until the overlap has been reconciled.
                for item in trip.slices:
                    item.event.ingest_status = "needs_reconciliation"
                continue
            buy_ids = sorted({item.event.external_execution_id for item in trip.slices if _side_sign(item.event.side) > 0})
            sell_ids = sorted({item.event.external_execution_id for item in trip.slices if _side_sign(item.event.side) < 0})
            warnings = [
                "The live execution stream has no completeness watermark; reconcile broker fills "
                "before treating this trade boundary as final."
            ]
            if trip.fees is None:
                warnings.append(
                    "Commission/fees were unavailable from the live broker event and remain unreconciled."
                )
            trade = Trade(
                account_id=connection.account_id,
                primary_import_session_id=None,
                external_position_id=None,
                external_pair_id=f"broker:{connection.id}:{fingerprint[:16]}",
                external_buy_fill_id=",".join(buy_ids) or None,
                external_sell_fill_id=",".join(sell_ids) or None,
                duplicate_fingerprint=fingerprint,
                symbol=trip.symbol,
                root_symbol=root_symbol(trip.symbol),
                product=None,
                product_description=None,
                contract_quantity=trip.quantity,
                side=trip.side,
                entry_price=trip.entry_price,
                exit_price=trip.exit_price,
                gross_pnl=trip.gross_pnl,
                fees=trip.fees,
                net_pnl=trip.net_pnl,
                currency=trip.currency,
                entry_timestamp=trip.entry_timestamp,
                exit_timestamp=trip.exit_timestamp,
                duration_seconds=max(0, int((trip.exit_timestamp - trip.entry_timestamp).total_seconds())),
                tick_size=None,
                source_quality="broker_live",
                reconciliation_status=(
                    "live_fees_pending"
                    if trip.fees is None
                    else "live_stream_unverified"
                ),
                source_payload={
                    "source": "broker_live",
                    "provider": connection.provider,
                    "connection_id": str(connection.id),
                    "source_namespace": connection.source_namespace,
                    "source_account_name": connection.source_account_name,
                    "execution_ids": sorted({item.event.external_execution_id for item in trip.slices}),
                    "execution_allocations": _trip_allocation_rows(trip),
                    "final_execution_id": max(
                        trip.slices,
                        key=lambda item: (_as_utc(item.event.executed_at), item.event.created_at, str(item.event.id)),
                    ).event.external_execution_id,
                    "canonical_contract": canonical_contract_key(trip.symbol, trip.entry_timestamp),
                    "point_value": str(trip.point_value),
                    "warnings": warnings,
                },
            )
            db.add(trade)
            db.flush()
            created.append(trade)
            existing_broker_trades.append(trade)
            used_event_ids.update(item.event.id for item in trip.slices)

    if used_event_ids:
        for event in events:
            if event.id in used_event_ids and event.ingest_status != "needs_reconciliation":
                event.ingest_status = "materialized"
    if created:
        reconcile_unmatched_captures(db, connection.user_id, account_id=connection.account_id)
    return created
