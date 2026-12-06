"""initial schema

Revision ID: 0001
Revises:
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# PostgreSQL ENUM types are standalone schema objects: dropping the tables
# does not drop the types, so a downgrade/upgrade cycle must manage them
# explicitly or the second upgrade fails with DuplicateObject.
_ENUMS: dict[str, tuple[str, ...]] = {
    "reservationstatus": ("ACTIVE", "CONFIRMED", "RELEASED", "EXPIRED"),
    "movementtype": ("RESTOCK", "RESERVE", "CONFIRM", "RELEASE", "EXPIRE"),
}


def _enum_column_type(name: str) -> sa.Enum:
    """Enum type for a column, creating the PG type exactly once."""
    bind = op.get_bind()
    values = _ENUMS[name]
    if bind.dialect.name == "postgresql":
        enum_type = postgresql.ENUM(*values, name=name, create_type=False)
        enum_type.create(bind, checkfirst=True)
        return enum_type
    return sa.Enum(*values, name=name)


def upgrade() -> None:
    op.create_table(
        "products",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("sku", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("stock_on_hand", sa.Integer(), nullable=False),
        sa.Column("stock_reserved", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "stock_on_hand >= 0", name="ck_products_on_hand_non_negative"
        ),
        sa.CheckConstraint(
            "stock_reserved >= 0", name="ck_products_reserved_non_negative"
        ),
        sa.CheckConstraint(
            "stock_reserved <= stock_on_hand",
            name="ck_products_reserved_lte_on_hand",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_products_sku"), "products", ["sku"], unique=True)

    op.create_table(
        "reservations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("status", _enum_column_type("reservationstatus"), nullable=False),
        sa.Column("customer_reference", sa.String(length=120), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("quantity > 0", name="ck_reservations_quantity_positive"),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_reservations_idempotency_key"),
        "reservations",
        ["idempotency_key"],
        unique=True,
    )
    op.create_index(op.f("ix_reservations_product_id"), "reservations", ["product_id"])
    op.create_index(op.f("ix_reservations_status"), "reservations", ["status"])
    op.create_index(
        "ix_reservations_status_expires",
        "reservations",
        ["status", "expires_at"],
    )

    op.create_table(
        "stock_movements",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("reservation_id", sa.Integer(), nullable=True),
        sa.Column("movement_type", _enum_column_type("movementtype"), nullable=False),
        sa.Column("delta_on_hand", sa.Integer(), nullable=False),
        sa.Column("delta_reserved", sa.Integer(), nullable=False),
        sa.Column("balance_on_hand_after", sa.Integer(), nullable=False),
        sa.Column("balance_reserved_after", sa.Integer(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "balance_on_hand_after >= 0",
            name="ck_movements_on_hand_non_negative",
        ),
        sa.CheckConstraint(
            "balance_reserved_after >= 0",
            name="ck_movements_reserved_non_negative",
        ),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"]),
        sa.ForeignKeyConstraint(["reservation_id"], ["reservations.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_stock_movements_movement_type"),
        "stock_movements",
        ["movement_type"],
    )
    op.create_index(
        op.f("ix_stock_movements_product_id"), "stock_movements", ["product_id"]
    )
    op.create_index(
        op.f("ix_stock_movements_reservation_id"),
        "stock_movements",
        ["reservation_id"],
    )
    op.create_index(
        "ix_movements_product_created",
        "stock_movements",
        ["product_id", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_movements_product_created", table_name="stock_movements")
    op.drop_index(
        op.f("ix_stock_movements_reservation_id"), table_name="stock_movements"
    )
    op.drop_index(op.f("ix_stock_movements_product_id"), table_name="stock_movements")
    op.drop_index(
        op.f("ix_stock_movements_movement_type"), table_name="stock_movements"
    )
    op.drop_table("stock_movements")

    op.drop_index("ix_reservations_status_expires", table_name="reservations")
    op.drop_index(op.f("ix_reservations_status"), table_name="reservations")
    op.drop_index(op.f("ix_reservations_product_id"), table_name="reservations")
    op.drop_index(op.f("ix_reservations_idempotency_key"), table_name="reservations")
    op.drop_table("reservations")

    op.drop_index(op.f("ix_products_sku"), table_name="products")
    op.drop_table("products")

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for name in _ENUMS:
            postgresql.ENUM(name=name).drop(bind, checkfirst=True)
