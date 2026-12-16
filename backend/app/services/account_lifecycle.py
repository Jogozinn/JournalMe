"""Account history links. This service never changes a ledger or broker mapping."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import (
    AccountLifecycleStatus,
    AccountPromotion,
    AuditEvent,
    PropPayoutRecord,
    Trade,
    TradingAccount,
    User,
)
from app.services.balance import resolve_account_balances


def stage(account: TradingAccount) -> str:
    return account.stage or (
        account.account_type.value
        if account.account_type.value in {"evaluation", "funded"}
        else "trading"
    )


def outcome(account: TradingAccount) -> str:
    return account.outcome or {
        "passed": "passed",
        "blown": "failed",
    }.get(account.lifecycle_status.value, "pending")


def metadata(account: TradingAccount) -> dict[str, Any]:
    return {
        "stage": stage(account),
        "outcome": outcome(account),
        "account_status": "archived"
        if not account.active
        else ("closed" if account.lifecycle_status.value == "closed" else "active"),
        "stage_started_on": str(account.stage_started_on) if account.stage_started_on else None,
        "evaluation_fee": str(account.evaluation_fee)
        if account.evaluation_fee is not None
        else None,
        "activation_fee": str(account.activation_fee)
        if account.activation_fee is not None
        else None,
    }


def promotion_dict(link: AccountPromotion) -> dict[str, str]:
    return {
        "id": str(link.id),
        "predecessor_id": str(link.predecessor_id),
        "successor_id": str(link.successor_id),
        "promoted_on": str(link.promoted_on),
    }


def audit(db: Session, account: TradingAccount, action: str, before=None, after=None, reason=None):
    db.add(
        AuditEvent(
            user_id=account.user_id,
            account_id=account.id,
            entity_type="account_lifecycle",
            entity_id=str(account.id),
            action=action,
            before_json=before,
            after_json=after,
            reason=reason,
        )
    )


def links_for(db: Session, account_id: UUID):
    return db.scalars(
        select(AccountPromotion).where(
            or_(
                AccountPromotion.predecessor_id == account_id,
                AccountPromotion.successor_id == account_id,
            )
        )
    ).all()


def promote(db: Session, predecessor: TradingAccount, successor: TradingAccount, promoted_on: date):
    # Serialize lifecycle edits for this owner on PostgreSQL; unique constraints
    # also protect concurrent links on SQLite. Lock before reading the graph.
    db.scalar(select(User).where(User.id == predecessor.user_id).with_for_update())
    db.refresh(predecessor)
    db.refresh(successor)
    if predecessor.user_id != successor.user_id:
        raise HTTPException(404, "Account not found.")
    expected = {"evaluation": "funded", "funded": "live"}.get(stage(predecessor))
    if predecessor.id == successor.id or expected is None or stage(successor) != expected:
        raise HTTPException(422, "Promotion must link evaluation to funded, or funded to live.")
    if (
        not predecessor.active
        or not successor.active
        or outcome(predecessor) == "failed"
        or predecessor.lifecycle_status == AccountLifecycleStatus.CLOSED
        or successor.lifecycle_status == AccountLifecycleStatus.CLOSED
    ):
        raise HTTPException(422, "Select active accounts with a passing predecessor.")
    if promoted_on > date.today():
        raise HTTPException(422, "Promotion date cannot be in the future.")
    if predecessor.stage_started_on and promoted_on < predecessor.stage_started_on:
        raise HTTPException(422, "Promotion precedes the recorded stage start.")
    accounts = select(TradingAccount.id).where(TradingAccount.user_id == predecessor.user_id)
    links = list(
        db.scalars(select(AccountPromotion).where(AccountPromotion.predecessor_id.in_(accounts)))
    )
    if any(x.predecessor_id == predecessor.id or x.successor_id == successor.id for x in links):
        raise HTTPException(409, "An account is already linked. Correct the existing link first.")
    edges = {x.predecessor_id: x.successor_id for x in links}
    visited = {predecessor.id}
    cursor = successor.id
    while cursor is not None:
        if cursor in visited:
            raise HTTPException(422, "Circular account history is not allowed.")
        visited.add(cursor)
        cursor = edges.get(cursor)
    for link in links:
        if (link.successor_id == predecessor.id and link.promoted_on > promoted_on) or (
            link.predecessor_id == successor.id and link.promoted_on < promoted_on
        ):
            raise HTTPException(422, "Promotion dates must follow the account journey order.")
    link = AccountPromotion(
        predecessor_id=predecessor.id,
        successor_id=successor.id,
        promoted_on=promoted_on,
        previous_status=predecessor.lifecycle_status.value,
        previous_outcome=predecessor.outcome,
    )
    before = metadata(predecessor)
    predecessor.lifecycle_status = AccountLifecycleStatus.PASSED
    predecessor.outcome = "passed"
    db.add(link)
    db.flush()
    audit(db, predecessor, "promote", before, {**metadata(predecessor), **promotion_dict(link)})
    return link


def unlink(db: Session, account: TradingAccount, reason: str):
    db.scalar(select(User).where(User.id == account.user_id).with_for_update())
    db.refresh(account)
    link = db.scalar(select(AccountPromotion).where(AccountPromotion.predecessor_id == account.id))
    if link is None:
        raise HTTPException(404, "Promotion not found.")
    before = {**promotion_dict(link), **metadata(account)}
    if account.lifecycle_status == AccountLifecycleStatus.PASSED:
        account.lifecycle_status = AccountLifecycleStatus(link.previous_status)
    account.outcome = link.previous_outcome or {
        "passed": "passed",
        "blown": "failed",
    }.get(link.previous_status, "pending")
    db.delete(link)
    audit(db, account, "unlink", before, metadata(account), reason)


def journey(
    db: Session, user_id: UUID, account_id: UUID | None, metrics: Callable
) -> dict[str, Any]:
    accounts = list(
        db.scalars(
            select(TradingAccount)
            .where(TradingAccount.user_id == user_id)
            .order_by(TradingAccount.created_at)
        )
    )
    owned = {a.id: a for a in accounts}
    links = list(
        db.scalars(
            select(AccountPromotion).where(
                AccountPromotion.predecessor_id.in_(owned), AccountPromotion.successor_id.in_(owned)
            )
        )
    )
    selected = set(owned) if account_id is None else {account_id}
    eligible_successor_ids = []
    if account_id is not None:
        if account_id not in owned:
            raise HTTPException(404, "Account not found.")
        target = {"evaluation": "funded", "funded": "live"}.get(stage(owned[account_id]))
        linked = {x.successor_id for x in links}
        eligible_successor_ids = [
            str(a.id)
            for a in accounts
            if a.active
            and stage(a) == target
            and a.id not in linked
            and a.lifecycle_status != AccountLifecycleStatus.CLOSED
        ]
        while True:
            expanded = selected | {
                i
                for link in links
                for i in (link.predecessor_id, link.successor_id)
                if link.predecessor_id in selected or link.successor_id in selected
            }
            if selected == expanded:
                break
            selected = expanded
    accounts = [a for a in accounts if a.id in selected]
    links = [x for x in links if x.predecessor_id in selected]
    trades = list(
        db.scalars(
            select(Trade)
            .where(Trade.account_id.in_(selected))
            .order_by(Trade.exit_timestamp, Trade.id)
        )
    )
    payouts = list(
        db.scalars(select(PropPayoutRecord).where(PropPayoutRecord.account_id.in_(selected)))
    )
    balances = resolve_account_balances(db, accounts)
    entries = []
    for account in accounts:
        items = [t for t in trades if t.account_id == account.id]
        perf = metrics(items)
        # Drawdown belongs to this account alone, never a concatenated journey.
        running = peak = drawdown = Decimal("0")
        for trade in items:
            running += trade.net_pnl
            peak = max(peak, running)
            drawdown = min(drawdown, running - peak)
        promotion = next((x for x in links if x.predecessor_id == account.id), None)
        days = (
            (promotion.promoted_on - account.stage_started_on).days
            if (promotion and account.stage_started_on)
            else None
        )
        entries.append(
            {
                "id": str(account.id),
                "name": account.name,
                "currency": account.currency,
                **metadata(account),
                "metrics": perf,
                "max_drawdown": str(drawdown),
                "balance_resolution": balances[account.id].as_dict(),
                "days_to_pass": days,
            }
        )
    # Never sum unlike currencies or substitute approved/requested payouts for receipt.
    summaries = []
    for currency in sorted({a.currency for a in accounts}):
        group = [a for a in accounts if a.currency == currency]
        ids = {a.id for a in group}
        evals = [a for a in group if stage(a) == "evaluation"]
        paid = [
            p
            for p in payouts
            if p.account_id in ids
            and stage(owned[p.account_id]) in {"funded", "live"}
            and p.status == "approved"
            and p.received_date is not None
        ]
        payout_total = (
            sum((p.received_amount for p in paid if p.received_amount is not None), Decimal("0"))
            if (paid and all(p.received_amount is not None for p in paid))
            else None
        )
        evaluation_fees = (
            sum((a.evaluation_fee for a in evals), Decimal("0"))
            if (evals and all(a.evaluation_fee is not None for a in evals))
            else None
        )
        activated = [a for a in group if stage(a) in {"funded", "live"}]
        activation_fees = (
            sum((a.activation_fee for a in activated), Decimal("0"))
            if (activated and all(a.activation_fee is not None for a in activated))
            else None
        )
        net = (
            payout_total - evaluation_fees - activation_fees
            if all(v is not None for v in (payout_total, evaluation_fees, activation_fees))
            else None
        )
        summaries.append(
            {
                "currency": currency,
                "evaluation_attempts": len(evals),
                "passes": sum(outcome(a) == "passed" for a in evals),
                "failures": sum(outcome(a) == "failed" for a in evals),
                "funded_accounts_earned": sum(
                    x.successor_id in ids and stage(owned[x.predecessor_id]) == "evaluation"
                    for x in links
                ),
                "received_payouts": str(payout_total) if payout_total is not None else None,
                "evaluation_fees": str(evaluation_fees) if evaluation_fees is not None else None,
                "activation_fees": str(activation_fees) if activation_fees is not None else None,
                "actual_net_earnings": str(net) if net is not None else None,
                "by_stage": [
                    {
                        "stage": s,
                        **metrics(
                            [
                                t
                                for t in trades
                                if t.account_id in ids and stage(owned[t.account_id]) == s
                            ]
                        ),
                    }
                    for s in ("evaluation", "funded", "live", "trading")
                ],
            }
        )
    events = list(
        db.scalars(
            select(AuditEvent)
            .where(
                AuditEvent.user_id == user_id,
                AuditEvent.account_id.in_(selected),
                AuditEvent.entity_type == "account_lifecycle",
            )
            .order_by(AuditEvent.created_at)
        )
    )
    return {
        "eligible_successor_ids": eligible_successor_ids,
        "accounts": entries,
        "promotions": [promotion_dict(x) for x in links],
        "summaries": summaries,
        "events": [
            {
                "action": e.action,
                "account_id": str(e.account_id),
                "at": e.created_at.isoformat(),
                "reason": e.reason,
                "before": e.before_json,
                "after": e.after_json,
            }
            for e in events
        ],
    }
