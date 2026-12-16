"""JM-AL01 regressions use isolated in-memory accounts and bridge uploads."""

import io
import json
import zipfile
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from test_account_management import _trade
from test_ninjatrader_bridge import _client

from app.api.phase2 import router as phase2_router
from app.models import (
    AccountPromotion,
    AccountType,
    AuditEvent,
    BrokerConnection,
    BrokerExecutionEvent,
    PropPayoutCycle,
    PropPayoutRecord,
    PropRuleProfile,
    PropRuleProfileVersion,
    Trade,
    TradingAccount,
    User,
)


@pytest.fixture
def setup():
    client, db, user, evaluation = _client()
    db.execute(text("PRAGMA foreign_keys=ON"))
    client.app.include_router(phase2_router, prefix="/api/v1")
    funded = TradingAccount(
        user_id=user.id,
        name="Funded",
        account_type=AccountType.FUNDED,
        external_account_id="FUNDED-source",
        starting_balance=Decimal("50000"),
    )
    live = TradingAccount(
        user_id=user.id,
        name="Live",
        account_type=AccountType.FUNDED,
        stage="live",
        external_account_id="LIVE-source",
    )
    db.add_all([funded, live])
    db.commit()
    yield client, db, user, evaluation, funded, live
    db.close()


def promote(client, predecessor, successor, day="2026-09-10"):
    return client.post(
        f"/api/v1/accounts/{predecessor.id}/promotion",
        json={
            "successor_id": str(successor.id),
            "promoted_on": day,
            "outcome": "passed",
        },
    )


def test_registered_accounts_promote_twice_without_moving_history(setup):
    client, db, _, evaluation, funded, live = setup
    evaluation.stage_started_on = date(2026, 9, 1)
    original = _trade(evaluation)
    db.add(original)
    db.commit()
    original_id = original.id
    assert promote(client, evaluation, funded).status_code == 201
    assert promote(client, funded, live, "2026-09-20").status_code == 201
    assert db.get(Trade, original_id).account_id == evaluation.id
    assert len(db.scalars(select(TradingAccount)).all()) == 3
    assert len(db.scalars(select(AccountPromotion)).all()) == 2
    assert client.get(f"/api/v1/accounts/{evaluation.id}").json()["outcome"] == "passed"
    journey = client.get(f"/api/v1/account-journeys?account_id={live.id}").json()
    assert len(journey["accounts"]) == 3
    entry = next(a for a in journey["accounts"] if a["id"] == str(evaluation.id))
    assert entry["days_to_pass"] == 9
    assert entry["metrics"]["total_trades"] == 1
    assert journey["summaries"][0]["funded_accounts_earned"] == 1
    assert journey["summaries"][0]["passes"] == 1
    assert len(journey["events"]) == 2


def test_invalid_duplicate_dates_and_ownership(setup):
    client, db, _, evaluation, funded, live = setup
    assert promote(client, evaluation, evaluation).status_code == 422
    assert promote(client, evaluation, live).status_code == 422
    assert promote(client, live, evaluation).status_code == 422
    assert promote(client, evaluation, funded, "2099-01-01").status_code == 422
    assert promote(client, evaluation, funded).status_code == 201
    assert promote(client, evaluation, funded).status_code == 409
    other_eval = TradingAccount(
        user_id=evaluation.user_id, name="Another evaluation", account_type=AccountType.EVALUATION
    )
    db.add(other_eval)
    db.commit()
    assert promote(client, other_eval, funded).status_code == 409
    assert promote(client, funded, live, "2026-09-01").status_code == 422
    stranger = User(email="foreign@jm.test", display_name="Other")
    db.add(stranger)
    db.flush()
    foreign = TradingAccount(
        user_id=stranger.id, name="Foreign funded", account_type=AccountType.FUNDED
    )
    db.add(foreign)
    db.commit()
    assert promote(client, other_eval, foreign).status_code == 404
    assert client.get(f"/api/v1/account-journeys?account_id={foreign.id}").status_code == 404
    assert (
        client.request(
            "DELETE", f"/api/v1/accounts/{foreign.id}/promotion", json={"reason": "wrong account"}
        ).status_code
        == 404
    )


def test_circular_graph_is_rejected_even_if_legacy_link_is_invalid(setup):
    client, db, _, evaluation, funded, _ = setup
    db.add(
        AccountPromotion(
            predecessor_id=funded.id,
            successor_id=evaluation.id,
            promoted_on=date(2026, 9, 1),
            previous_status="active",
        )
    )
    db.commit()
    response = promote(client, evaluation, funded)
    assert response.status_code == 422
    assert "Circular" in response.text


def test_stage_status_and_outcome_remain_independent(setup):
    client, _, _, evaluation, funded, _ = setup
    assert promote(client, evaluation, funded).status_code == 201
    path = f"/api/v1/accounts/{evaluation.id}"
    closed = client.patch(path, json={"lifecycle_status": "closed"})
    assert closed.status_code == 200, closed.text
    assert closed.json()["stage"] == "evaluation"
    assert closed.json()["outcome"] == "passed"
    assert closed.json()["account_status"] == "closed"
    assert (
        client.request(
            "DELETE", path + "/promotion", json={"reason": "Incorrect successor"}
        ).status_code
        == 204
    )
    corrected = client.get(path).json()
    assert corrected["account_status"] == "closed"
    assert corrected["outcome"] == "pending"


def test_correction_keeps_accounts_trades_and_audit(setup):
    client, db, _, evaluation, funded, _ = setup
    db.add(_trade(evaluation))
    db.commit()
    assert promote(client, evaluation, funded).status_code == 201
    path = f"/api/v1/accounts/{evaluation.id}"
    assert client.patch(path, json={"stage": "live"}).status_code == 409
    assert client.patch(path, json={"outcome": "failed"}).status_code == 409
    assert client.patch(path, json={"stage_started_on": "2026-10-01"}).status_code == 422
    assert client.request("DELETE", path + "/promotion", json={"reason": "  "}).status_code == 422
    assert (
        client.request(
            "DELETE", path + "/promotion", json={"reason": "Wrong registered account"}
        ).status_code
        == 204
    )
    assert client.get(path).json()["outcome"] == "pending"
    replacement = TradingAccount(
        user_id=evaluation.user_id, name="Correct funded", account_type=AccountType.FUNDED
    )
    db.add(replacement)
    db.commit()
    assert promote(client, evaluation, replacement).status_code == 201
    assert len(db.scalars(select(Trade)).all()) == 1
    assert len(db.scalars(select(TradingAccount)).all()) == 4
    assert (
        db.scalar(select(AuditEvent).where(AuditEvent.action == "unlink")).reason
        == "Wrong registered account"
    )


def test_new_successor_uses_existing_creation_workflow(setup):
    client, _, _, evaluation, _, _ = setup
    created = client.post(
        "/api/v1/accounts/from-preset",
        json={
            "account": {"name": "New funded", "account_type": "funded", "stage": "funded"},
            "preset": {"preset_key": "custom"},
        },
    )
    assert created.status_code == 201
    response = client.post(
        f"/api/v1/accounts/{evaluation.id}/promotion",
        json={
            "successor_id": created.json()["id"],
            "promoted_on": "2026-09-10",
            "outcome": "passed",
        },
    )
    assert response.status_code == 201


def test_linked_stage_cannot_be_changed_by_a_preset(setup):
    from test_presets import _catalog

    from app.schemas import PropPresetApply
    from app.services.presets import PresetConfigurationError, apply_preset

    client, db, _, evaluation, funded, _ = setup
    _catalog(db, "lucidflex-eval-50k", "Test", "evaluation", {}, [])
    db.commit()
    assert promote(client, evaluation, funded).status_code == 201
    with pytest.raises(PresetConfigurationError, match="Correct promotion links"):
        apply_preset(db, funded, PropPresetApply(preset_key="lucidflex-eval-50k"))
    assert funded.account_type == AccountType.FUNDED


def test_analytics_separate_evaluation_profit_received_payouts_and_unknowns(setup):
    client, db, _, evaluation, funded, live = setup
    db.add_all([_trade(evaluation), _trade(funded), _trade(live)])
    evaluation.evaluation_fee = Decimal("100")
    funded.activation_fee = Decimal("50")
    live.activation_fee = Decimal("0")
    assert promote(client, evaluation, funded).status_code == 201
    assert promote(client, funded, live, "2026-09-20").status_code == 201
    # Existing payouts are reused; approval alone is not evidence of receipt.
    profile = PropRuleProfile(account_id=funded.id, firm_name="Test", max_loss=Decimal("2000"))
    db.add(profile)
    db.flush()
    version = PropRuleProfileVersion(
        profile_id=profile.id, version_number=1, effective_date=date(2026, 9, 1), rules_json={}
    )
    db.add(version)
    db.flush()
    cycle = PropPayoutCycle(
        account_id=funded.id, profile_version_id=version.id, start_date=date(2026, 9, 1)
    )
    db.add(cycle)
    db.flush()
    payout = PropPayoutRecord(
        cycle_id=cycle.id,
        account_id=funded.id,
        request_date=date(2026, 9, 21),
        approved_date=date(2026, 9, 22),
        requested_amount=Decimal("1000"),
        trader_amount=Decimal("950"),
        status="approved",
    )
    db.add(payout)
    db.commit()
    path = f"/api/v1/account-journeys?account_id={evaluation.id}"
    summary = client.get(path).json()["summaries"][0]
    assert summary["received_payouts"] is None
    assert summary["actual_net_earnings"] is None
    receipt_path = f"/api/v1/prop-rules/{funded.id}/payouts/{payout.id}"
    assert (
        client.patch(
            receipt_path,
            json={
                "status": "approved",
                "received_date": "2026-09-01",
                "received_amount": "900",
                "reason": "Invalid date",
            },
        ).status_code
        == 422
    )
    assert (
        client.patch(
            receipt_path,
            json={
                "status": "approved",
                "received_date": "2099-01-01",
                "received_amount": "900",
                "reason": "Invalid date",
            },
        ).status_code
        == 422
    )
    receipt = client.patch(
        receipt_path,
        json={
            "status": "approved",
            "received_date": "2026-09-23",
            "received_amount": "900",
            "reason": "Bank receipt confirmed",
        },
    )
    assert receipt.status_code == 200, receipt.text
    data = client.get(path).json()
    summary = data["summaries"][0]
    assert Decimal(summary["actual_net_earnings"]) == Decimal("750")
    assert Decimal(summary["received_payouts"]) == Decimal("900")
    assert all(a["metrics"]["total_trades"] == 1 for a in data["accounts"])
    assert all(Decimal(a["metrics"]["net_pnl"]) == 98 for a in data["accounts"])
    assert all(s["total_trades"] == 1 for s in summary["by_stage"][:3])
    evaluation.evaluation_fee = None
    db.commit()
    assert client.get(path).json()["summaries"][0]["actual_net_earnings"] is None


def test_excluded_trades_do_not_enter_journey_analytics(setup):
    client, db, _, evaluation, _, _ = setup
    excluded = _trade(evaluation)
    excluded.accounting_status = "excluded"
    excluded.accounting_exclusion_reason = "Duplicate evidence"
    db.add(excluded)
    db.commit()
    data = client.get(f"/api/v1/account-journeys?account_id={evaluation.id}").json()
    assert data["accounts"][0]["metrics"]["total_trades"] == 0


def test_ordinary_accounts_failures_currencies_and_missing_start(setup):
    client, db, user, evaluation, funded, _ = setup
    ordinary = TradingAccount(
        user_id=user.id, name="Personal", account_type=AccountType.PERSONAL, currency="EUR"
    )
    failed = TradingAccount(
        user_id=user.id, name="Failed", account_type=AccountType.EVALUATION, outcome="failed"
    )
    db.add_all([ordinary, failed])
    db.commit()
    assert promote(client, failed, funded).status_code == 422
    data = client.get("/api/v1/account-journeys").json()
    assert len(data["summaries"]) == 2
    assert next(a for a in data["accounts"] if a["id"] == str(ordinary.id))["stage"] == "trading"
    assert next(s for s in data["summaries"] if s["currency"] == "USD")["failures"] == 1
    assert all(a["days_to_pass"] is None for a in data["accounts"])


def test_delayed_ninjatrader_uploads_keep_original_authorized_sources(setup):
    client, db, _, evaluation, funded, _ = setup
    installation = client.post(
        "/api/v1/broker-connections",
        json={
            "provider": "ninjatrader",
            "connection_type": "bridge_installation",
            "display_name": "Installation",
        },
    ).json()
    token = client.post(f"/api/v1/broker-connections/{installation['id']}/bridge-token").json()[
        "bridge_token"
    ]
    headers = {"Authorization": f"Bearer {token}"}
    for name in ("Eval-source", "Funded-source", "Pending-source"):
        assert (
            client.post(
                "/api/v1/broker-bridge/discovered-accounts",
                headers=headers,
                json={
                    "source_namespace": "Test",
                    "source_account_name": name,
                },
            ).status_code
            == 200
        )
    sources = {
        s["source_account_name"]: s
        for s in client.get("/api/v1/broker-connections").json()
        if s["installation_id"]
    }
    for name, account in (("Eval-source", evaluation), ("Funded-source", funded)):
        assert (
            client.post(
                f"/api/v1/broker-connections/{sources[name]['id']}/authorize-source",
                json={"account_id": str(account.id)},
            ).status_code
            == 200
        )
    before = {
        s.id: (s.account_id, s.external_account_id, dict(s.metadata_json))
        for s in db.scalars(select(BrokerConnection))
    }
    assert promote(client, evaluation, funded).status_code == 201
    after = {
        s.id: (s.account_id, s.external_account_id, dict(s.metadata_json))
        for s in db.scalars(select(BrokerConnection))
    }
    assert before == after
    entry = {
        "source_namespace": "Test",
        "source_account_name": "Eval-source",
        "external_execution_id": "delayed-open",
        "symbol": "MNQ 12-26",
        "side": "buy",
        "quantity": "1",
        "price": "100",
        "point_value": "2",
        "executed_at": "2026-09-01T14:00:00+00:00",
    }
    assert client.post("/api/v1/broker-bridge/executions", json=entry).status_code == 401
    assert (
        client.post(
            "/api/v1/broker-bridge/executions",
            headers=headers,
            json={**entry, "source_account_name": "Pending-source"},
        ).status_code
        == 409
    )
    for name in ("Eval-source", "Funded-source"):
        opened = {**entry, "source_account_name": name}
        assert (
            client.post(
                "/api/v1/broker-bridge/executions", headers=headers, json=opened
            ).status_code
            == 201
        )
        assert client.post("/api/v1/broker-bridge/executions", headers=headers, json=opened).json()[
            "duplicate"
        ]
        closed = {
            **opened,
            "external_execution_id": "delayed-close",
            "side": "sell",
            "price": "105",
            "executed_at": "2026-09-01T14:05:00+00:00",
        }
        assert (
            client.post(
                "/api/v1/broker-bridge/executions", headers=headers, json=closed
            ).status_code
            == 201
        )
    assert len(db.scalars(select(BrokerExecutionEvent)).all()) == 4
    assert {t.account_id for t in db.scalars(select(Trade))} == {evaluation.id, funded.id}
    assert len(db.scalars(select(Trade)).all()) == 2


def test_research_pack_remains_v3_and_account_owned(setup):
    client, _, _, evaluation, funded, _ = setup
    assert promote(client, evaluation, funded).status_code == 201
    response = client.get(f"/api/v1/exports/waverr-research.zip?account_id={evaluation.id}")
    assert response.status_code == 200, response.text if response.status_code != 200 else ""
    with zipfile.ZipFile(io.BytesIO(response.content)) as pack:
        manifest = json.loads(pack.read("manifest.json"))
        state = json.loads(pack.read("dataset/account_state.json"))
        assert manifest["schema_version"] == 3
        assert manifest["account"]["id"] == str(evaluation.id)
        assert state["account"]["stage"] == "evaluation"
        assert state["lifecycle"]["promotions"][0]["successor_id"] == str(funded.id)
        assert json.loads(pack.read("dataset/trades.json")) == []
