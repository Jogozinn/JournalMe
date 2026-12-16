"""Add source-scoped accounts beneath a bridge installation.

Revision ID: 0016
Revises: 0015
"""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SQLite cannot ALTER existing foreign/unique constraints. Alembic's
    # existing batch mechanism preserves rows while rebuilding that table.
    with op.batch_alter_table("broker_connections") as batch:
        batch.add_column(sa.Column("installation_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("source_namespace", sa.String(160), nullable=True))
        batch.add_column(sa.Column("source_account_name", sa.String(160), nullable=True))
        batch.create_index("ix_broker_connections_installation_id", ["installation_id"])
        batch.create_foreign_key(
            "fk_broker_connections_installation_id", "broker_connections",
            ["installation_id"], ["id"], ondelete="SET NULL",
        )
        batch.create_unique_constraint(
            "uq_bridge_installation_source_account",
            ["installation_id", "source_namespace", "source_account_name"],
        )


def downgrade() -> None:
    with op.batch_alter_table("broker_connections") as batch:
        batch.drop_constraint("uq_bridge_installation_source_account", type_="unique")
        batch.drop_constraint("fk_broker_connections_installation_id", type_="foreignkey")
        batch.drop_index("ix_broker_connections_installation_id")
        batch.drop_column("source_account_name")
        batch.drop_column("source_namespace")
        batch.drop_column("installation_id")
