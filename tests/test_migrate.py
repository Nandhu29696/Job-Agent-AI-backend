"""Startup schema sync: added columns must also get their indexes and foreign keys."""
import logging

import pytest
from sqlalchemy import Column, ForeignKey, Integer, MetaData, Table, inspect, text

from app.db.migrate import sync_schema


def _schemas(child_has_parent_column: bool = False) -> tuple[MetaData, MetaData]:
    """An 'old release' schema and a 'new release' schema that adds mig_child.parent_id."""
    old = MetaData()
    Table("mig_parent", old, Column("id", Integer, primary_key=True))
    old_child = [Column("id", Integer, primary_key=True)]
    if child_has_parent_column:  # legacy column without FK or index
        old_child.append(Column("parent_id", Integer, nullable=True))
    Table("mig_child", old, *old_child)

    new = MetaData()
    Table("mig_parent", new, Column("id", Integer, primary_key=True))
    Table("mig_child", new, Column("id", Integer, primary_key=True),
          Column("parent_id", Integer, ForeignKey("mig_parent.id", ondelete="CASCADE"),
                 nullable=True, index=True))
    return old, new


def _describe(conn, table: str) -> dict:
    insp = inspect(conn)
    return {
        "columns": {c["name"] for c in insp.get_columns(table)},
        "indexes": [tuple(i["column_names"]) for i in insp.get_indexes(table)],
        "fks": {(tuple(f["constrained_columns"]), f["referred_table"]) for f in insp.get_foreign_keys(table)},
    }


@pytest.fixture
async def scratch_tables(engine):
    yield
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE IF EXISTS mig_child, mig_parent CASCADE"))


async def test_added_column_gets_index_and_foreign_key(engine, scratch_tables):
    old, new = _schemas()
    async with engine.begin() as conn:
        await conn.run_sync(old.create_all)
        await conn.run_sync(sync_schema, new)
        info = await conn.run_sync(_describe, "mig_child")

    assert "parent_id" in info["columns"]
    assert ("parent_id",) in info["indexes"]
    assert (("parent_id",), "mig_parent") in info["fks"]


async def test_sync_is_idempotent(engine, scratch_tables):
    old, new = _schemas()
    async with engine.begin() as conn:
        await conn.run_sync(old.create_all)
    for _ in range(2):
        async with engine.begin() as conn:
            await conn.run_sync(sync_schema, new)
    async with engine.connect() as conn:
        info = await conn.run_sync(_describe, "mig_child")

    assert info["indexes"].count(("parent_id",)) == 1
    assert len(info["fks"]) == 1


async def test_orphan_rows_skip_foreign_key_without_blocking_startup(engine, scratch_tables, caplog):
    old, new = _schemas(child_has_parent_column=True)
    async with engine.begin() as conn:
        await conn.run_sync(old.create_all)
        await conn.execute(text("INSERT INTO mig_child (id, parent_id) VALUES (1, 999)"))  # no parent 999

    with caplog.at_level(logging.WARNING, logger="job_agent.migrate"):
        async with engine.begin() as conn:
            await conn.run_sync(sync_schema, new)  # must not raise
            info = await conn.run_sync(_describe, "mig_child")

    assert ("parent_id",) in info["indexes"]  # index still created after the FK failure
    assert info["fks"] == set()
    assert "could not add foreign key" in caplog.text


async def test_real_models_restore_a_missing_index(engine):
    async with engine.begin() as conn:
        await conn.execute(text("DROP INDEX ix_users_google_id"))
        await conn.run_sync(sync_schema)
        info = await conn.run_sync(_describe, "users")

    assert ("google_id",) in info["indexes"]


async def test_existing_audit_log_table_gains_organization_link(engine):
    """Upgrade path for Phase 1: audit_logs predates the organization_id column."""
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE audit_logs DROP COLUMN organization_id"))
        await conn.run_sync(sync_schema)
        info = await conn.run_sync(_describe, "audit_logs")

    assert "organization_id" in info["columns"]
    assert ("organization_id",) in info["indexes"]
    assert (("organization_id",), "organizations") in info["fks"]
