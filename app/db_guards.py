"""Database-level append-only guard for the stock ledger.

The application only ever INSERTs StockMovement rows, but that alone
does not stop another code path, script, or SQL session from rewriting
history. These triggers make the database itself reject UPDATE and
DELETE on ``stock_movements``:

* PostgreSQL: BEFORE UPDATE OR DELETE trigger raising check_violation.
* SQLite: BEFORE UPDATE / BEFORE DELETE triggers with RAISE(ABORT).

Installed by Alembic migration 0002 on migrated databases and by an
``after_create`` listener on the create_all path (SQLite local/tests),
so both schema routes carry the same guard.

Honest scope: triggers guard UPDATE/DELETE. They do not stop a
privileged user from TRUNCATE, dropping the trigger, or inserting a
forged row; that is a permissions problem, not an append-only one.
"""

from __future__ import annotations

from sqlalchemy import text

PG_FUNCTION = """
CREATE OR REPLACE FUNCTION forbid_stock_movement_mutation()
RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'stock_movements is append-only: % is not allowed', TG_OP
        USING ERRCODE = 'check_violation';
END;
$$ LANGUAGE plpgsql
"""

PG_TRIGGER = """
CREATE TRIGGER trg_stock_movements_append_only
BEFORE UPDATE OR DELETE ON stock_movements
FOR EACH ROW EXECUTE FUNCTION forbid_stock_movement_mutation()
"""

SQLITE_TRIGGERS = (
    """
    CREATE TRIGGER trg_stock_movements_no_update
    BEFORE UPDATE ON stock_movements
    BEGIN
        SELECT RAISE(ABORT, 'stock_movements is append-only: UPDATE is not allowed');
    END
    """,
    """
    CREATE TRIGGER trg_stock_movements_no_delete
    BEFORE DELETE ON stock_movements
    BEGIN
        SELECT RAISE(ABORT, 'stock_movements is append-only: DELETE is not allowed');
    END
    """,
)


def install_ledger_guard(connection) -> None:
    """Create the append-only triggers for the connection's dialect."""
    dialect = connection.dialect.name
    if dialect == "postgresql":
        connection.execute(text(PG_FUNCTION))
        connection.execute(
            text(
                "DROP TRIGGER IF EXISTS trg_stock_movements_append_only "
                "ON stock_movements"
            )
        )
        connection.execute(text(PG_TRIGGER))
    elif dialect == "sqlite":
        for statement in SQLITE_TRIGGERS:
            connection.execute(text(statement))
    # Other dialects: no guard; documented in README.


def drop_ledger_guard(connection) -> None:
    dialect = connection.dialect.name
    if dialect == "postgresql":
        connection.execute(
            text(
                "DROP TRIGGER IF EXISTS trg_stock_movements_append_only "
                "ON stock_movements"
            )
        )
        connection.execute(
            text("DROP FUNCTION IF EXISTS forbid_stock_movement_mutation()")
        )
    elif dialect == "sqlite":
        connection.execute(text("DROP TRIGGER IF EXISTS trg_stock_movements_no_update"))
        connection.execute(text("DROP TRIGGER IF EXISTS trg_stock_movements_no_delete"))
