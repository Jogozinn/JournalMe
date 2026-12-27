from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services.decision_evidence import moment_stage


def test_prospective_evidence_requires_pre_entry_capture_and_receipt():
    entry = datetime(2026, 12, 22, 14, 30, tzinfo=timezone.utc)
    trade = SimpleNamespace(entry_timestamp=entry)
    moment = SimpleNamespace(recorded_live=True, phase="pre_entry", captured_at=entry-timedelta(minutes=1),
                             created_at=entry-timedelta(seconds=30))
    assert moment_stage(moment, trade) == "decision_time"
    moment.created_at = entry
    assert moment_stage(moment, trade) == "execution_or_later"
    moment.created_at = entry + timedelta(hours=1)
    assert moment_stage(moment, trade) == "timing_unverified"
    moment.recorded_live = False
    assert moment_stage(moment, trade) == "retrospective_addition"


def test_wait_retains_prospective_no_trade_context():
    stamp = datetime(2026, 12, 22, 14, 30, tzinfo=timezone.utc)
    moment = SimpleNamespace(recorded_live=True, phase="wait", captured_at=stamp, created_at=stamp)
    assert moment_stage(moment, wait=True) == "decision_time"
    assert moment_stage(moment) == "timing_unverified"
