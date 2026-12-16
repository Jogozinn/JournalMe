"""SQLite bridge upgrade preserves source rows and explicit target settings."""
import importlib.util
from pathlib import Path
from uuid import uuid4
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.config import Settings
from app.migrations import _alembic_config

def test_explicit_migration_settings_are_retained_for_alembic_environment():
 settings=Settings(database_url='sqlite:///explicit-target.sqlite3',auto_migrate=False,bootstrap_local_data=False)
 config=_alembic_config(settings)
 assert config.attributes['journalme_settings'] is settings
 assert config.get_main_option('sqlalchemy.url')==settings.database_url

def test_sqlite_bridge_migration_round_trip_preserves_legacy_source_identity():
 file=Path(__file__).resolve().parents[1]/'alembic/versions/0016_bridge_installation_accounts.py'
 spec=importlib.util.spec_from_file_location('wr02b_bridge_migration',file);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
 engine=sa.create_engine('sqlite://')
 with engine.begin() as db:
  db.execute(sa.text('CREATE TABLE broker_connections (id VARCHAR(32) PRIMARY KEY, external_account_id TEXT, status TEXT, metadata_json JSON)'))
  identifier=uuid4().hex
  db.execute(sa.text('INSERT INTO broker_connections VALUES(:id,:account,:status,:metadata)'),{'id':identifier,'account':'synthetic-account','status':'connected','metadata':'{"read_only":true}'})
  before=db.execute(sa.text('SELECT id,external_account_id,status,metadata_json FROM broker_connections')).fetchall()
  with Operations.context(MigrationContext.configure(db)):module.upgrade()
  after=db.execute(sa.text('SELECT id,external_account_id,status,metadata_json FROM broker_connections')).fetchall()
  assert before==after
  assert {'installation_id','source_namespace','source_account_name'} <= {x['name'] for x in sa.inspect(db).get_columns('broker_connections')}
  assert any(x['name']=='fk_broker_connections_installation_id' for x in sa.inspect(db).get_foreign_keys('broker_connections'))
  assert any(x['name']=='uq_bridge_installation_source_account' for x in sa.inspect(db).get_unique_constraints('broker_connections'))
  with Operations.context(MigrationContext.configure(db)):module.downgrade()
  assert before==db.execute(sa.text('SELECT id,external_account_id,status,metadata_json FROM broker_connections')).fetchall()
 engine.dispose()
