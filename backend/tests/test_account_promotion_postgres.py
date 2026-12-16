"""Optional real PostgreSQL rehearsal; accepts only a new loopback test database."""

import importlib.util
import os
from datetime import date
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from test_account_management import _trade

from app.config import Settings
from app.database import Base
from app.migrations import read_database_revision, upgrade_database
from app.models import AccountType, BrokerConnection, Trade, TradingAccount
from app.services.account_lifecycle import promote


def test_postgres_0017_to_0018_and_independent_accounts():
    target = os.getenv("JM_AL01_TEST_POSTGRES_URL")
    if not target:
        pytest.skip("Set JM_AL01_TEST_POSTGRES_URL to an empty loopback jm_al01_* database.")
    url = make_url(target)
    assert url.host in {"127.0.0.1", "localhost"} and url.database.startswith("jm_al01_")
    engine = create_engine(url)
    assert inspect(engine).get_table_names() == [], "Rehearsal target must be empty."
    # Emulate a 0017 schema by creating the current metadata, removing only the
    # empty 0018 additions, then retaining real legacy rows for the upgrade.
    Base.metadata.create_all(engine)
    path = Path(__file__).resolve().parents[1] / "alembic/versions/0018_account_promotions.py"
    spec = importlib.util.spec_from_file_location("jm_al01_pg_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as db:
        with Operations.context(MigrationContext.configure(db)):
            module.downgrade()
        db.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
        db.execute(text("INSERT INTO alembic_version VALUES ('0017')"))
        # Use reflected legacy columns rather than the newer ORM for these rows.
        import sqlalchemy as sa

        metadata = sa.MetaData()
        users = sa.Table("users", metadata, autoload_with=db)
        accounts = sa.Table("trading_accounts", metadata, autoload_with=db)
        from datetime import datetime, timezone
        from uuid import uuid4

        now = datetime.now(timezone.utc)
        owner, evaluation, funded = uuid4(), uuid4(), uuid4()
        db.execute(
            users.insert().values(
                id=owner, email="pg@jm.test", display_name="Test", created_at=now, updated_at=now
            )
        )
        for identifier, kind in ((evaluation, "EVALUATION"), (funded, "FUNDED")):
            db.execute(
                accounts.insert().values(
                    id=identifier,
                    user_id=owner,
                    name=kind,
                    provider="manual",
                    account_type=kind,
                    timezone="America/New_York",
                    currency="USD",
                    active=True,
                    include_in_learning=True,
                    lifecycle_status="active",
                    created_at=now,
                    updated_at=now,
                )
            )
        before = db.execute(select(accounts).order_by(accounts.c.id)).all()
    settings = Settings(
        database_url=target,
        data_provider="local",
        storage_provider="local",
        auto_migrate=False,
        bootstrap_local_data=False,
    )
    upgrade_database("0018", settings)
    assert read_database_revision(settings) == "0018"
    with engine.connect() as db:
        assert db.execute(select(accounts).order_by(accounts.c.id)).all() == before
        assert (
            db.scalar(
                text("SELECT relrowsecurity FROM pg_class WHERE oid='account_promotions'::regclass")
            )
            is True
        )
        assert (
            db.scalar(text("SELECT count(*) FROM pg_policies WHERE tablename='account_promotions'"))
            == 0
        )
    with Session(engine) as db:
        predecessor, successor = db.get(TradingAccount, evaluation), db.get(TradingAccount, funded)
        assert predecessor.account_type == AccountType.EVALUATION
        trade = _trade(predecessor)
        connection = BrokerConnection(
            user_id=owner,
            account_id=evaluation,
            provider="ninjatrader",
            display_name="Legacy source",
            external_account_id="Eval-source",
            metadata_json={"cursor": "retain"},
        )
        db.add_all([trade, connection])
        db.commit()
        promote(db, predecessor, successor, date(2026, 9, 10))
        db.commit()
        assert db.get(Trade, trade.id).account_id == evaluation
        assert db.get(BrokerConnection, connection.id).account_id == evaluation
        assert connection.metadata_json == {"cursor": "retain"}
        assert predecessor.outcome == "passed"
        assert db.scalar(select(Trade).where(Trade.account_id == funded)) is None
    engine.dispose()
