"""JM-AL01: additive account journey metadata; no ledger or broker changes.

Revision ID: 0018
Revises: 0017
"""

import sqlalchemy as sa

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable metadata preserves existing rows verbatim. Legacy type/status remain
    # authoritative until the user explicitly records stage/outcome information.
    for name, kind in [
        ("stage", sa.String(20)),
        ("outcome", sa.String(20)),
        ("stage_started_on", sa.Date()),
        ("evaluation_fee", sa.Numeric(18, 4)),
        ("activation_fee", sa.Numeric(18, 4)),
    ]:
        op.add_column("trading_accounts", sa.Column(name, kind, nullable=True))
    op.add_column("prop_payout_records", sa.Column("received_date", sa.Date(), nullable=True))
    op.add_column(
        "prop_payout_records", sa.Column("received_amount", sa.Numeric(18, 4), nullable=True)
    )
    op.create_table(
        "account_promotions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "predecessor_id",
            sa.Uuid(),
            sa.ForeignKey("trading_accounts.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "successor_id",
            sa.Uuid(),
            sa.ForeignKey("trading_accounts.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("promoted_on", sa.Date(), nullable=False),
        sa.Column("previous_status", sa.String(20), nullable=False),
        sa.Column("previous_outcome", sa.String(20), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("predecessor_id <> successor_id", name="ck_promotion_distinct"),
    )
    if op.get_context().dialect.name == "postgresql":
        # Lifecycle writes must pass server domain validation, like auth_identities.
        op.execute("ALTER TABLE account_promotions ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    bind = op.get_bind()
    if (
        bind.scalar(sa.text("SELECT count(*) FROM account_promotions"))
        or bind.scalar(
            sa.text(
                "SELECT count(*) FROM trading_accounts WHERE stage IS NOT NULL "
                "OR outcome IS NOT NULL OR stage_started_on IS NOT NULL "
                "OR evaluation_fee IS NOT NULL OR activation_fee IS NOT NULL"
            )
        )
        or bind.scalar(
            sa.text(
                "SELECT count(*) FROM prop_payout_records "
                "WHERE received_date IS NOT NULL OR received_amount IS NOT NULL"
            )
        )
    ):
        raise RuntimeError(
            "Cannot discard recorded lifecycle history; "
            "retain 0018 when rolling back application code."
        )
    op.drop_table("account_promotions")
    with op.batch_alter_table("prop_payout_records") as batch:
        batch.drop_column("received_amount")
        batch.drop_column("received_date")
    with op.batch_alter_table("trading_accounts") as batch:
        for name in ("stage", "outcome", "stage_started_on", "evaluation_fee", "activation_fee"):
            batch.drop_column(name)
