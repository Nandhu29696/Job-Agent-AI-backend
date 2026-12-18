"""
Lightweight, idempotent schema sync run on startup.

`Base.metadata.create_all` creates missing tables (with their indexes and
foreign keys) but never alters existing ones, so a column added to a model
later would be missing in databases created by an older release. This adds:

- any missing column, using the model's type and server_default;
- any index the model declares that the table lacks;
- any foreign key the model declares that the table lacks.

`ALTER TABLE ... ADD COLUMN` emits only the bare column, which is why indexes
and foreign keys are handled separately. Index and foreign-key creation can
fail on existing data (duplicates for a unique index, orphan rows for a foreign
key); such failures are logged and skipped so startup is never blocked.

It never drops or modifies existing columns, indexes or constraints.
"""
import logging
from typing import Callable

from sqlalchemy import MetaData, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.schema import AddConstraint, CreateColumn

from app.database import Base

logger = logging.getLogger("job_agent.migrate")


def _try_ddl(conn: Connection, description: str, run: Callable[[], None]) -> bool:
    """Run optional DDL; on failure log and continue.

    PostgreSQL DDL is transactional, so a savepoint keeps one failure from
    aborting the surrounding transaction. MySQL commits DDL implicitly, where a
    savepoint would not survive the statement, so it runs directly.
    """
    try:
        if conn.dialect.name == "postgresql":
            with conn.begin_nested():
                run()
        else:
            run()
        return True
    except Exception as exc:  # noqa: BLE001 — optional DDL must not block startup
        logger.warning("Schema sync: could not %s: %s", description, exc)
        return False


def _add_missing_columns(conn: Connection, metadata: MetaData) -> None:
    inspector = inspect(conn)
    existing_tables = set(inspector.get_table_names())

    for table in metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        existing_cols = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing_cols:
                continue
            if not column.nullable and column.server_default is None:
                logger.warning(
                    "Cannot auto-add NOT NULL column %s.%s without server_default",
                    table.name, column.name,
                )
                continue
            col_sql = CreateColumn(column).compile(dialect=conn.dialect)
            ddl = f"ALTER TABLE {table.name} ADD COLUMN {col_sql}"
            logger.info("Schema sync: %s", ddl)
            conn.exec_driver_sql(ddl)


def _indexed_column_sets(inspector, table_name: str) -> set[tuple[str, ...]]:
    """Column tuples already covered by an index, unique constraint or primary key."""
    covered = {
        tuple(ix["column_names"])
        for ix in inspector.get_indexes(table_name)
        if ix.get("column_names") and all(ix["column_names"])  # skip expression indexes
    }
    covered |= {tuple(uc["column_names"]) for uc in inspector.get_unique_constraints(table_name)}
    pk = inspector.get_pk_constraint(table_name).get("constrained_columns")
    if pk:
        covered.add(tuple(pk))
    return covered


def _add_missing_indexes_and_foreign_keys(conn: Connection, metadata: MetaData) -> None:
    inspector = inspect(conn)  # fresh inspector: columns may have just been added
    existing_tables = set(inspector.get_table_names())

    for table in metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        existing_cols = {c["name"] for c in inspector.get_columns(table.name)}

        covered = _indexed_column_sets(inspector, table.name)
        for index in table.indexes:
            cols = tuple(c.name for c in index.columns)
            if not cols or cols in covered or not set(cols) <= existing_cols:
                continue
            logger.info("Schema sync: CREATE INDEX %s ON %s %s", index.name, table.name, cols)
            if _try_ddl(conn, f"create index {index.name} on {table.name}", lambda i=index: i.create(conn)):
                covered.add(cols)

        existing_fks = {
            (tuple(fk["constrained_columns"]), fk["referred_table"])
            for fk in inspector.get_foreign_keys(table.name)
        }
        for fk in table.foreign_key_constraints:
            cols = tuple(c.name for c in fk.columns)
            referred = fk.referred_table.name
            if (cols, referred) in existing_fks or not set(cols) <= existing_cols or referred not in existing_tables:
                continue
            logger.info("Schema sync: ADD FOREIGN KEY %s.%s -> %s", table.name, cols, referred)
            _try_ddl(conn, f"add foreign key {table.name}{cols} -> {referred}",
                     lambda c=fk: conn.execute(AddConstraint(c)))


def sync_schema(conn: Connection, metadata: MetaData | None = None) -> None:
    metadata = metadata if metadata is not None else Base.metadata
    metadata.create_all(conn)
    _add_missing_columns(conn, metadata)
    _add_missing_indexes_and_foreign_keys(conn, metadata)
