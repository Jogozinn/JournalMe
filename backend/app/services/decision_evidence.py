"""Classify journal evidence using capture and durable receipt times."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select

from app.models import CaptureEvent, TradingEpisode


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def timely_capture(captured_at: datetime, received_at: datetime) -> bool:
    elapsed = _utc(received_at) - _utc(captured_at)
    return -timedelta(seconds=5) <= elapsed <= timedelta(minutes=15)


def moment_stage(moment, trade=None, *, wait=False) -> str:
    if not moment.recorded_live or moment.phase == "post_trade":
        return "retrospective_addition"
    if not moment.created_at or not timely_capture(moment.captured_at, moment.created_at):
        return "timing_unverified"
    if trade is not None:
        cutoff = _utc(trade.entry_timestamp)
        if max(_utc(moment.captured_at), _utc(moment.created_at)) >= cutoff:
            return "execution_or_later"
        if moment.phase in {"pre_entry", "confirmation"}:
            return "decision_time"
    if trade is None and moment.phase in {"pre_entry", "confirmation"}:
        return "prospective_idea"
    if wait and moment.phase == "wait":
        return "decision_time"
    return "timing_unverified"


def trade_evidence(db, user_id, trades) -> dict:
    by_id = {trade.id: trade for trade in trades}
    if not by_id:
        return {}
    rows = db.execute(
        select(CaptureEvent, TradingEpisode.matched_trade_id)
        .outerjoin(TradingEpisode, (TradingEpisode.id == CaptureEvent.episode_id)
                   & (TradingEpisode.user_id == user_id)
                   & (TradingEpisode.account_id == CaptureEvent.account_id))
        .where(CaptureEvent.user_id == user_id,
               CaptureEvent.account_id.in_({trade.account_id for trade in trades}),
               or_(CaptureEvent.matched_trade_id.in_(by_id), TradingEpisode.matched_trade_id.in_(by_id)))
        .order_by(CaptureEvent.created_at, CaptureEvent.id)
    ).all()
    evidence = {trade_id: [] for trade_id in by_id}
    for moment, episode_trade in rows:
        if moment.match_status == "dismissed" or (moment.matched_trade_id and moment.match_status != "matched"):
            continue
        trade_id = moment.matched_trade_id or episode_trade
        trade = by_id.get(trade_id)
        if trade is None or trade.account_id != moment.account_id:
            continue
        stage = moment_stage(moment, trade) if moment.matched_trade_id else "episode_context"
        evidence[trade_id].append({
            "capture_id": str(moment.id), "stage": stage, "phase": moment.phase,
            "captured_at": _utc(moment.captured_at).isoformat(),
            "received_at": _utc(moment.created_at).isoformat() if moment.created_at else None,
            "link_basis": "capture_match" if moment.matched_trade_id else "episode_match",
        })
    return evidence


def summarize_decision_evidence(evidence: dict) -> dict:
    prospective = [str(trade_id) for trade_id, moments in evidence.items()
                   if any(moment["stage"] == "decision_time" for moment in moments)]
    return {
        "trades_examined": len(evidence), "prospective_trades": len(prospective),
        "trade_ids": prospective[:20],
    }
