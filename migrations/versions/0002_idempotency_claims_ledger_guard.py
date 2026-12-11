"""idempotency claims + append-only ledger triggers

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "idempotency_claims",
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("reservation_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["reservation_id"], ["reservations.id"]),
        sa.PrimaryKeyConstraint("idempotency_key"),
    )
    op.create_index(
        op.f("ix_idempotency_claims_reservation_id"),
        "idempotency_claims",
        ["reservation_id"],
    )
    # Backfill: every existing reservation already owns its key.
    op.execute(
        """
        INSERT INTO idempotency_claims
            (idempotency_key, request_fingerprint, reservation_id, created_at)
        SELECT idempotency_key, request_fingerprint, id, created_at
        FROM reservations
        """
    )

    # Append-only ledger guard (see app/db_guards.py).
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION forbid_stock_movement_mutation()
            RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION
                    'stock_movements is append-only: % is not allowed', TG_OP
                    USING ERRCODE = 'check_violation';
            END;
            $$ LANGUAGE plpgsql
            """
        )
        op.execute(
            "DROP TRIGGER IF EXISTS trg_stock_movements_append_only ON stock_movements"
        )
        op.execute(
            """
            CREATE TRIGGER trg_stock_movements_append_only
            BEFORE UPDATE OR DELETE ON stock_movements
            FOR EACH ROW EXECUTE FUNCTION forbid_stock_movement_mutation()
            """
        )
    elif bind.dialect.name == "sqlite":
        op.execute(
            """
            CREATE TRIGGER trg_stock_movements_no_update
            BEFORE UPDATE ON stock_movements
            BEGIN
                SELECT RAISE(
                    ABORT, 'stock_movements is append-only: UPDATE is not allowed'
                );
            END
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_stock_movements_no_delete
            BEFORE DELETE ON stock_movements
            BEGIN
                SELECT RAISE(
                    ABORT, 'stock_movements is append-only: DELETE is not allowed'
                );
            END
            """
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            "DROP TRIGGER IF EXISTS trg_stock_movements_append_only ON stock_movements"
        )
        op.execute("DROP FUNCTION IF EXISTS forbid_stock_movement_mutation()")
    elif bind.dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS trg_stock_movements_no_update")
        op.execute("DROP TRIGGER IF EXISTS trg_stock_movements_no_delete")

    op.drop_index(
        op.f("ix_idempotency_claims_reservation_id"),
        table_name="idempotency_claims",
    )
    op.drop_table("idempotency_claims")
