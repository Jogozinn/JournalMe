"""The 0018 upgrade preserves legacy accounts and never edits execution records."""

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def migration():
    path = Path(__file__).resolve().parents[1] / "alembic/versions/0018_account_promotions.py"
    spec = importlib.util.spec_from_file_location("jm_al01_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_upgrade_preserves_legacy_values_and_refuses_lossy_downgrade():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as db:
        db.execute(sa.text("PRAGMA foreign_keys=ON"))
        db.execute(
            sa.text(
                "CREATE TABLE trading_accounts (id CHAR(32) PRIMARY KEY, "
                "account_type VARCHAR(20), lifecycle_status VARCHAR(20), external_account_id TEXT)"
            )
        )
        db.execute(
            sa.text("CREATE TABLE prop_payout_records (id CHAR(32) PRIMARY KEY, status TEXT)")
        )
        db.execute(
            sa.text(
                "CREATE TABLE trades (id CHAR(32) PRIMARY KEY, account_id CHAR(32), "
                "net_pnl NUMERIC, FOREIGN KEY(account_id) REFERENCES trading_accounts(id))"
            )
        )
        ids = [uuid4().hex for _ in range(5)]
        for identifier, kind, status in zip(
            ids,
            ("EVALUATION", "FUNDED", "PERSONAL", "SIMULATED", "EVALUATION"),
            ("passed", "active", "closed", "active", "blown"),
            strict=True,
        ):
            db.execute(
                sa.text("INSERT INTO trading_accounts VALUES (:id,:type,:status,:external)"),
                {"id": identifier, "type": kind, "status": status, "external": identifier},
            )
        db.execute(
            sa.text("INSERT INTO trades VALUES (:id,:account,98)"),
            {"id": uuid4().hex, "account": ids[0]},
        )
        before = db.execute(sa.text("SELECT * FROM trading_accounts ORDER BY id")).all()
        trades = db.execute(sa.text("SELECT * FROM trades")).all()
        with Operations.context(MigrationContext.configure(db)):
            migration().upgrade()
        assert (
            before
            == db.execute(
                sa.text(
                    "SELECT id,account_type,lifecycle_status,external_account_id "
                    "FROM trading_accounts ORDER BY id"
                )
            ).all()
        )
        assert trades == db.execute(sa.text("SELECT * FROM trades")).all()
        assert (
            db.scalar(
                sa.text(
                    "SELECT count(*) FROM trading_accounts "
                    "WHERE stage IS NOT NULL OR evaluation_fee IS NOT NULL"
                )
            )
            == 0
        )
        assert db.execute(sa.text("PRAGMA foreign_key_check")).all() == []
        db.execute(sa.text("UPDATE trading_accounts SET stage='live' WHERE id=:id"), {"id": ids[1]})
        with Operations.context(MigrationContext.configure(db)):
            with pytest.raises(RuntimeError, match="Cannot discard"):
                migration().downgrade()


def test_empty_metadata_downgrade_and_database_constraints():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as db:
        db.execute(sa.text("PRAGMA foreign_keys=ON"))
        db.execute(sa.text("CREATE TABLE trading_accounts (id CHAR(32) PRIMARY KEY)"))
        db.execute(sa.text("CREATE TABLE prop_payout_records (id CHAR(32) PRIMARY KEY)"))
        with Operations.context(MigrationContext.configure(db)):
            migration().upgrade()
        account = uuid4().hex
        db.execute(
            sa.text("INSERT INTO trading_accounts VALUES (:id,NULL,NULL,NULL,NULL,NULL)"),
            {"id": account},
        )
        with pytest.raises(sa.exc.IntegrityError):
            db.execute(
                sa.text(
                    "INSERT INTO account_promotions VALUES "
                    "(:id,:account,:account,'2026-09-10','active',NULL,'2026-09-10')"
                ),
                {"id": uuid4().hex, "account": account},
            )
        with Operations.context(MigrationContext.configure(db)):
            migration().downgrade()
        assert [c["name"] for c in sa.inspect(db).get_columns("trading_accounts")] == ["id"]
