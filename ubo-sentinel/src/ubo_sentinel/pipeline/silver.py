"""Silver: canonical entities, edges and designations for one snapshot set.

Silver merges records across datasets, so it is built per snapshot set; two
sets live side by side. It is derived from Bronze and can be rebuilt.
"""

import json
from typing import Any

import duckdb

from ubo_sentinel.models.entity import Entity
from ubo_sentinel.models.provenance import Provenance
from ubo_sentinel.models.relationship import Relationship
from ubo_sentinel.models.reporting_exception import ReportingException
from ubo_sentinel.models.sanction import Sanction
from ubo_sentinel.pipeline.digest import fold_tables

_PROVENANCE = """
    source TEXT NOT NULL,
    source_record_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    as_of DATE NOT NULL,
    confidence DOUBLE NOT NULL"""

# Table -> (columns after `snapshot_set_id`, key within a set). The key orders
# the rows for `silver_digest`, and the build checks it is unique (`duplicate_keys`).
# The tables have no PRIMARY KEY: DuckDB maintains one on every write, and on a
# registry-sized set deleting a set's rows for a rebuild took minutes per table
# with it and none without.
_TABLES: dict[str, tuple[str, str]] = {
    "silver_entities": (
        f"""
    id TEXT NOT NULL,
    lei TEXT,
    registration_authority_id TEXT,
    registration_number TEXT,
    legal_name TEXT NOT NULL,
    aliases TEXT[] NOT NULL,
    jurisdiction TEXT,
    status TEXT NOT NULL,
    lei_status TEXT,
    entity_type TEXT NOT NULL,
    birth_dates TEXT[] NOT NULL,
    nationalities TEXT[] NOT NULL,
    repex_reason TEXT,{_PROVENANCE},
    supporting_records JSON NOT NULL""",
        "id",
    ),
    # Source record -> the entity it belongs to. `joined_by` is SELF for the
    # record that describes the entity, otherwise the identifier it shares.
    "silver_entity_xref": (
        """
    source TEXT NOT NULL,
    source_record_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    joined_by TEXT NOT NULL,
    is_primary BOOLEAN NOT NULL""",
        "source, source_record_id",
    ),
    # Every name of an entity with its normalised form; `kind` is legal_name or alias.
    "silver_entity_names": (
        """
    entity_id TEXT NOT NULL,
    name TEXT NOT NULL,
    name_norm TEXT NOT NULL,
    kind TEXT NOT NULL""",
        "entity_id, name",
    ),
    # Two entities that may be the same one. They are never merged.
    "silver_entity_links": (
        """
    entity_id_a TEXT NOT NULL,
    entity_id_b TEXT NOT NULL,
    match_type TEXT NOT NULL,
    confidence DOUBLE NOT NULL,
    name_a TEXT NOT NULL,
    name_b TEXT NOT NULL""",
        "entity_id_a, entity_id_b",
    ),
    "silver_relationships": (
        f"""
    id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    object_id TEXT NOT NULL,
    rel_type TEXT NOT NULL,
    pct DECIMAL(7,4),
    pct_low DECIMAL(7,4),
    pct_high DECIMAL(7,4),
    pct_bounds TEXT,
    interest TEXT NOT NULL,
    basis TEXT NOT NULL,
    is_ultimate BOOLEAN NOT NULL,
    valid_from DATE,
    valid_to DATE,
    is_current BOOLEAN NOT NULL,{_PROVENANCE},
    supporting_records JSON NOT NULL""",
        "id",
    ),
    "silver_sanctions": (
        f"""
    id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    designated_entity_id TEXT NOT NULL,
    program TEXT NOT NULL,
    list_date DATE,
    list_source TEXT NOT NULL,
    is_active BOOLEAN NOT NULL,
    start_date DATE,
    end_date DATE,
    match_type TEXT NOT NULL,
    match_confidence DOUBLE NOT NULL,{_PROVENANCE}""",
        "id",
    ),
    "silver_reporting_exceptions": (
        f"""
    entity_id TEXT NOT NULL,
    category TEXT NOT NULL,
    reason TEXT NOT NULL,{_PROVENANCE}""",
        "source, source_record_id",
    ),
    # Gaps that belong to the set, not to one screen. `code` is a `GapCode`.
    "silver_gaps": (
        f"""
    code TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    detail JSON NOT NULL,{_PROVENANCE}""",
        "code, subject_id",
    ),
    # Source records that were not loaded, and why.
    "silver_rejects": (
        f"""
    dataset TEXT NOT NULL,
    reason TEXT NOT NULL,
    detail TEXT NOT NULL,{_PROVENANCE}""",
        "dataset, source, source_record_id",
    ),
}

SILVER_TABLES = tuple(_TABLES)

# `built_at` is the only wall-clock value in Silver; no id or hash reads it.
_BUILDS_DDL = """
CREATE TABLE IF NOT EXISTS silver_builds (
    snapshot_set_id TEXT PRIMARY KEY,
    engine_version TEXT NOT NULL,
    params JSON NOT NULL,
    counts JSON NOT NULL,
    silver_digest TEXT NOT NULL,
    built_at TIMESTAMP NOT NULL
)
"""


class SilverError(ValueError):
    """Silver cannot be built for this snapshot set. Nothing was written."""


def _column_names(columns: str) -> list[str]:
    return ["snapshot_set_id", *(line.split()[0] for line in columns.strip().splitlines())]


def _drop_outdated(con: duckdb.DuckDBPyConnection) -> None:
    """Drop Silver when a table has the columns or the key constraint of an earlier version.

    Silver is derived from Bronze, so nothing is lost: `ubo normalize` builds it again.
    """
    keyed = con.execute(
        "SELECT DISTINCT table_name FROM duckdb_constraints()"
        " WHERE constraint_type = 'PRIMARY KEY' AND table_name IN (SELECT unnest(?))",
        [list(_TABLES)],
    ).fetchall()
    if keyed:
        for table in (*_TABLES, "silver_builds"):
            con.execute(f"DROP TABLE IF EXISTS {table}")
        return
    existing: dict[str, list[str]] = {}
    for table, column in con.execute(
        "SELECT table_name, column_name FROM information_schema.columns"
        " WHERE table_name LIKE 'silver_%' ORDER BY table_name, ordinal_position"
    ).fetchall():
        existing.setdefault(table, []).append(column)
    if any(
        table in existing and existing[table] != _column_names(columns)
        for table, (columns, _) in _TABLES.items()
    ):
        for table in (*_TABLES, "silver_builds"):
            con.execute(f"DROP TABLE IF EXISTS {table}")


def create_schema(con: duckdb.DuckDBPyConnection) -> None:
    _drop_outdated(con)
    for table, (columns, _) in _TABLES.items():
        con.execute(
            f"CREATE TABLE IF NOT EXISTS {table} (\n    snapshot_set_id TEXT NOT NULL,{columns}\n)"
        )
    con.execute(_BUILDS_DDL)


def duplicate_keys(
    con: duckdb.DuckDBPyConnection, snapshot_set_id: str, read_from: dict[str, str] | None = None
) -> list[str]:
    """The tables in which two rows of the set share a key. Empty for a sound build."""
    read_from = read_from or {}
    found = []
    for table, (_, key) in _TABLES.items():
        rows, keys = con.execute(
            f"SELECT count(*), count(DISTINCT ({key})) FROM {read_from.get(table, table)}"
            " WHERE snapshot_set_id = ?",
            [snapshot_set_id],
        ).fetchone()
        if rows != keys:
            found.append(f"{table} ({rows - keys} rows share a key: {key})")
    return found


def silver_digest(
    con: duckdb.DuckDBPyConnection, snapshot_set_id: str, read_from: dict[str, str] | None = None
) -> str:
    """SHA-256 over every Silver row of a set, table by table in key order.

    The same Bronze rows and the same code give the same digest on any machine.
    `read_from` reads a table's rows from another table with its columns (the
    build's temp mirror), for the same digest before they are written.
    """
    return fold_tables(
        con,
        ((table, key) for table, (_, key) in _TABLES.items()),
        snapshot_set_id,
        read_from=read_from,
    )


def load_build(con: duckdb.DuckDBPyConnection, snapshot_set_id: str) -> dict[str, Any] | None:
    """The registry row of a built set, or None when the set is not built."""
    row = con.execute(
        "SELECT engine_version, params, counts, silver_digest FROM silver_builds"
        " WHERE snapshot_set_id = ?",
        [snapshot_set_id],
    ).fetchone()
    if row is None:
        return None
    engine_version, params, counts, digest = row
    return {
        "engine_version": engine_version,
        "params": json.loads(params),
        "counts": json.loads(counts),
        "silver_digest": digest,
    }


def is_built(con: duckdb.DuckDBPyConnection, snapshot_set_id: str) -> bool:
    return load_build(con, snapshot_set_id) is not None


def read_rows(
    con: duckdb.DuckDBPyConnection, table: str, snapshot_set_id: str
) -> list[dict[str, Any]]:
    """A set's rows of one Silver table as dicts, in key order."""
    if table not in _TABLES:
        raise ValueError(f"'{table}' is not a Silver table")
    cursor = con.execute(
        f"SELECT * EXCLUDE (snapshot_set_id) FROM {table} WHERE snapshot_set_id = ?"
        f" ORDER BY {_TABLES[table][1]}",
        [snapshot_set_id],
    )
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def fold_provenance(row: dict[str, Any]) -> dict[str, Any]:
    """Fold the five provenance columns into one `provenance` value."""
    fields = {field: row.pop(field) for field in Provenance.model_fields}
    if "supporting_records" in row:
        row["supporting_records"] = json.loads(row["supporting_records"])
    return {**row, "provenance": fields}


def read_entities(con: duckdb.DuckDBPyConnection, snapshot_set_id: str) -> list[Entity]:
    rows = read_rows(con, "silver_entities", snapshot_set_id)
    return [Entity.model_validate(fold_provenance(row)) for row in rows]


def read_relationships(
    con: duckdb.DuckDBPyConnection, snapshot_set_id: str, ended: bool = False
) -> list[Relationship]:
    """The set's edges in force on its `as_of`; with `ended`, those that are not (Step 22)."""
    rows = read_rows(con, "silver_relationships", snapshot_set_id)
    return [
        Relationship.model_validate(fold_provenance(row))
        for row in rows
        if row.pop("is_current") != ended
    ]


def read_sanctions(con: duckdb.DuckDBPyConnection, snapshot_set_id: str) -> list[Sanction]:
    rows = read_rows(con, "silver_sanctions", snapshot_set_id)
    return [Sanction.model_validate(fold_provenance(row)) for row in rows]


def read_reporting_exceptions(
    con: duckdb.DuckDBPyConnection, snapshot_set_id: str
) -> list[ReportingException]:
    rows = read_rows(con, "silver_reporting_exceptions", snapshot_set_id)
    return [ReportingException.model_validate(fold_provenance(row)) for row in rows]
