"""Gold: the graph a screen reads, for one snapshot set.

Gold holds what Silver does not have: each edge's upper and lower end, each
node's degrees, links in both directions and the name blocks the resolver
searches. It is derived from Silver and is rebuilt whenever Silver changes.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import duckdb

from ubo_sentinel import __version__
from ubo_sentinel.models.canonical import canonical_json
from ubo_sentinel.pipeline import silver
from ubo_sentinel.pipeline.bronze import SnapshotSet, transaction
from ubo_sentinel.pipeline.digest import fold_tables
from ubo_sentinel.pipeline.entity_linking import BLOCK_PREFIX_LENGTH
from ubo_sentinel.pipeline.name_match import block_tokens

_PROVENANCE = """
    source TEXT NOT NULL,
    source_record_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    as_of DATE NOT NULL,
    confidence DOUBLE NOT NULL"""

# Table -> (columns after `snapshot_set_id`, key within a set). The key orders
# the rows for `gold_digest`, and the build checks it is unique. The tables have
# no PRIMARY KEY and no index, as in Silver: no screen's lookup used them (each is
# a scan pruned by zone maps), and on a registry-sized set deleting a set's rows
# for a rebuild took 90 minutes with them.
_TABLES: dict[str, tuple[str, str]] = {
    # `up_degree` counts the edges the node is the lower end of (its owners,
    # parents and controllers); `down_degree` the edges it is the upper end of.
    "graph_nodes": (
        f"""
    id TEXT NOT NULL,
    label TEXT NOT NULL,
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
    supporting_records JSON NOT NULL,
    up_degree INTEGER NOT NULL,
    down_degree INTEGER NOT NULL""",
        "id",
    ),
    # `upper_id` is the owner, parent or controller; `lower_id` is the other end.
    # This is the one place that applies the direction of each relation.
    "graph_edges": (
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
    valid_to DATE,{_PROVENANCE},
    supporting_records JSON NOT NULL,
    upper_id TEXT NOT NULL,
    lower_id TEXT NOT NULL""",
        "id",
    ),
    # RELATED_TO edges (family, associates; Step 20), apart from `graph_edges` so
    # that no traversal walks one: a screen reads them only between nodes it has
    # already reached (`graph/projection.py`). No direction: `upper_id` and
    # `lower_id` are the ends in id order, as Silver stores them.
    "graph_related": (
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
    valid_to DATE,{_PROVENANCE},
    supporting_records JSON NOT NULL,
    upper_id TEXT NOT NULL,
    lower_id TEXT NOT NULL""",
        "id",
    ),
    # Edges no longer in force on their record's `as_of` (Step 22), apart from
    # `graph_edges` as relations are, so that no walker of it reads one: only an
    # as-of screen does (`graph/projection.py`). An ended edge's id holds its period.
    "graph_edges_ended": (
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
    valid_to DATE,{_PROVENANCE},
    supporting_records JSON NOT NULL,
    upper_id TEXT NOT NULL,
    lower_id TEXT NOT NULL""",
        "id",
    ),
    "graph_sanctions": (
        f"""
    id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    designated_node_id TEXT NOT NULL,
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
    # Every link once from each end.
    "graph_links": (
        """
    node_id TEXT NOT NULL,
    linked_node_id TEXT NOT NULL,
    match_type TEXT NOT NULL,
    confidence DOUBLE NOT NULL,
    name TEXT NOT NULL,
    linked_name TEXT NOT NULL""",
        "node_id, linked_node_id",
    ),
    # Every name under each of its blocks: the first letters of each word. With
    # its entity's type, which the scorer reads (Step 19).
    "graph_name_blocks": (
        """
    block TEXT NOT NULL,
    node_id TEXT NOT NULL,
    name TEXT NOT NULL,
    name_norm TEXT NOT NULL,
    kind TEXT NOT NULL,
    entity_type TEXT NOT NULL""",
        "block, node_id, name",
    ),
}

GOLD_TABLES = tuple(_TABLES)

# `built_at` is the only wall-clock value in Gold; no id or hash reads it.
_BUILDS_DDL = """
CREATE TABLE IF NOT EXISTS gold_builds (
    snapshot_set_id TEXT PRIMARY KEY,
    silver_digest TEXT NOT NULL,
    gold_digest TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    counts JSON NOT NULL,
    built_at TIMESTAMP NOT NULL
)
"""

_PROV = "source, source_record_id, snapshot_id, as_of, confidence"


class GoldError(ValueError):
    """Gold cannot be built for this snapshot set. Nothing was written."""


@dataclass(frozen=True)
class GoldSummary:
    snapshot_set_id: str
    # "built", "rebuilt" or "already built".
    status: str
    # Row count of each Gold table.
    counts: dict[str, int]
    gold_digest: str


def _column_names(columns: str) -> list[str]:
    return ["snapshot_set_id", *(line.split()[0] for line in columns.strip().splitlines())]


def _drop_outdated(con: duckdb.DuckDBPyConnection) -> None:
    """Drop Gold when a table has the columns, key constraint or indexes of an earlier version.

    Gold is derived from Silver, so nothing is lost: `ubo build-graph` builds it again.
    """
    keyed = con.execute(
        "SELECT table_name FROM duckdb_constraints()"
        " WHERE constraint_type = 'PRIMARY KEY' AND table_name IN (SELECT unnest($1))"
        " UNION ALL SELECT table_name FROM duckdb_indexes()"
        " WHERE table_name IN (SELECT unnest($1))",
        [list(_TABLES)],
    ).fetchall()
    if keyed:
        for table in (*_TABLES, "gold_builds"):
            con.execute(f"DROP TABLE IF EXISTS {table}")
        return
    existing: dict[str, list[str]] = {}
    for table, column in con.execute(
        "SELECT table_name, column_name FROM information_schema.columns"
        " WHERE table_name LIKE 'graph_%' ORDER BY table_name, ordinal_position"
    ).fetchall():
        existing.setdefault(table, []).append(column)
    if any(
        table in existing and existing[table] != _column_names(columns)
        for table, (columns, _) in _TABLES.items()
    ):
        for table in (*_TABLES, "gold_builds"):
            con.execute(f"DROP TABLE IF EXISTS {table}")


def create_schema(con: duckdb.DuckDBPyConnection) -> None:
    _drop_outdated(con)
    for table, (columns, _) in _TABLES.items():
        con.execute(
            f"CREATE TABLE IF NOT EXISTS {table} (\n    snapshot_set_id TEXT NOT NULL,{columns}\n)"
        )
    con.execute(_BUILDS_DDL)


def gold_digest(con: duckdb.DuckDBPyConnection, snapshot_set_id: str, silver_digest: str) -> str:
    """SHA-256 over the Silver digest and every Gold row of a set, in key order.

    It names the graph a screen read: the same Bronze rows and the same code
    give the same digest on any machine.
    """
    return fold_tables(
        con, ((table, key) for table, (_, key) in _TABLES.items()), snapshot_set_id, silver_digest
    )


def load_build(con: duckdb.DuckDBPyConnection, snapshot_set_id: str) -> dict[str, Any] | None:
    """The registry row of a built set, or None when the set is not built."""
    row = con.execute(
        "SELECT silver_digest, gold_digest, engine_version, counts FROM gold_builds"
        " WHERE snapshot_set_id = ?",
        [snapshot_set_id],
    ).fetchone()
    if row is None:
        return None
    silver_digest, digest, engine_version, counts = row
    stored = json.loads(counts)
    return {
        "silver_digest": silver_digest,
        "gold_digest": digest,
        "engine_version": engine_version,
        # Stored as canonical JSON, so in key order; given back in table order.
        "counts": {table: rows for table in GOLD_TABLES if (rows := stored.get(table)) is not None},
        # The tables the build wrote: a build from before a table existed is not
        # current, since its digest folds no such table (`graph_related`, Step 20).
        "tables": sorted(stored),
    }


def is_built(con: duckdb.DuckDBPyConnection, snapshot_set_id: str) -> bool:
    """True when Gold exists for the set and was built from the Silver it has now."""
    built = load_build(con, snapshot_set_id)
    source = silver.load_build(con, snapshot_set_id)
    return built is not None and source is not None and _is_current(built, source["silver_digest"])


def _is_current(built: dict[str, Any], silver_digest: str) -> bool:
    return (built["silver_digest"], built["engine_version"], built["tables"]) == (
        silver_digest,
        __version__,
        sorted(GOLD_TABLES),
    )


def build_gold(con: duckdb.DuckDBPyConnection, snapshot_set: SnapshotSet) -> GoldSummary:
    """Build Gold for one snapshot set. Building a current set changes nothing."""
    silver.create_schema(con)
    create_schema(con)
    set_id = snapshot_set.snapshot_set_id

    source = silver.load_build(con, set_id)
    if source is None:
        raise GoldError(
            f"Silver is not built for snapshot set {set_id}."
            f" Run 'ubo normalize --snapshot {set_id}' first."
        )
    silver_digest = source["silver_digest"]

    existing = load_build(con, set_id)
    if existing is not None and _is_current(existing, silver_digest):
        return GoldSummary(set_id, "already built", existing["counts"], existing["gold_digest"])

    if existing is not None:
        with transaction(con):
            for table in (*GOLD_TABLES, "gold_builds"):
                con.execute(f"DELETE FROM {table} WHERE snapshot_set_id = ?", [set_id])

    with transaction(con):
        _write_nodes(con, set_id)
        _write_edges(con, set_id)
        _write_sanctions(con, set_id)
        _write_links(con, set_id)
        _write_name_blocks(con, set_id)
        _check(con, set_id)
        counts = {table: _count(con, table, set_id) for table in GOLD_TABLES}
        digest = gold_digest(con, set_id, silver_digest)
        con.execute(
            "INSERT INTO gold_builds VALUES (?, ?, ?, ?, ?, ?)",
            [
                set_id,
                silver_digest,
                digest,
                __version__,
                canonical_json(counts).decode("utf-8"),
                datetime.now(UTC).replace(tzinfo=None),
            ],
        )
    return GoldSummary(set_id, "rebuilt" if existing else "built", counts, digest)


def _count(con: duckdb.DuckDBPyConnection, table: str, set_id: str) -> int:
    return con.execute(
        f"SELECT count(*) FROM {table} WHERE snapshot_set_id = ?", [set_id]
    ).fetchone()[0]


def _write_nodes(con: duckdb.DuckDBPyConnection, set_id: str) -> None:
    # The upper end of an edge: the subject, except that a child is consolidated
    # by its parent.
    con.execute(
        f"""
        INSERT INTO graph_nodes
        WITH ends AS (
            SELECT CASE WHEN rel_type = 'CONSOLIDATED_BY' THEN object_id ELSE subject_id END
                       AS upper_id,
                   CASE WHEN rel_type = 'CONSOLIDATED_BY' THEN subject_id ELSE object_id END
                       AS lower_id
            -- A relation is no owner and nothing owned; an ended edge is no longer one.
            FROM silver_relationships
            WHERE snapshot_set_id = ? AND rel_type <> 'RELATED_TO' AND is_current
        ), up AS (
            SELECT lower_id AS id, count(*) AS n FROM ends GROUP BY lower_id
        ), down AS (
            SELECT upper_id AS id, count(*) AS n FROM ends GROUP BY upper_id
        )
        SELECT e.snapshot_set_id, e.id, e.entity_type, e.lei, e.registration_authority_id,
            e.registration_number, e.legal_name, e.aliases, e.jurisdiction, e.status,
            e.lei_status, e.entity_type, e.birth_dates, e.nationalities, e.repex_reason,
            {", ".join(f"e.{c.strip()}" for c in _PROV.split(","))},
            e.supporting_records, coalesce(up.n, 0), coalesce(down.n, 0)
        FROM silver_entities e
        LEFT JOIN up ON up.id = e.id
        LEFT JOIN down ON down.id = e.id
        WHERE e.snapshot_set_id = ?
        """,
        [set_id, set_id],
    )


def _write_edges(con: duckdb.DuckDBPyConnection, set_id: str) -> None:
    for table, condition in (
        ("graph_edges", "rel_type <> 'RELATED_TO' AND is_current"),
        ("graph_related", "rel_type = 'RELATED_TO' AND is_current"),
        ("graph_edges_ended", "NOT is_current"),
    ):
        con.execute(
            f"""
            INSERT INTO {table}
            SELECT snapshot_set_id, id, subject_id, object_id, rel_type, pct,
                pct_low, pct_high, pct_bounds, interest, basis, is_ultimate,
                valid_from, valid_to, {_PROV}, supporting_records,
                CASE WHEN rel_type = 'CONSOLIDATED_BY' THEN object_id ELSE subject_id END,
                CASE WHEN rel_type = 'CONSOLIDATED_BY' THEN subject_id ELSE object_id END
            FROM silver_relationships WHERE snapshot_set_id = ? AND {condition}
            """,
            [set_id],
        )


def _write_sanctions(con: duckdb.DuckDBPyConnection, set_id: str) -> None:
    con.execute(
        f"""
        INSERT INTO graph_sanctions
        SELECT snapshot_set_id, id, entity_id, designated_entity_id, program, list_date,
            list_source, is_active, start_date, end_date, match_type, match_confidence, {_PROV}
        FROM silver_sanctions WHERE snapshot_set_id = ?
        """,
        [set_id],
    )


def _write_links(con: duckdb.DuckDBPyConnection, set_id: str) -> None:
    con.execute(
        """
        INSERT INTO graph_links
        SELECT snapshot_set_id, entity_id_a, entity_id_b, match_type, confidence, name_a, name_b
        FROM silver_entity_links WHERE snapshot_set_id = ?
        UNION ALL
        SELECT snapshot_set_id, entity_id_b, entity_id_a, match_type, confidence, name_b, name_a
        FROM silver_entity_links WHERE snapshot_set_id = ?
        """,
        [set_id, set_id],
    )


def _write_name_blocks(con: duckdb.DuckDBPyConnection, set_id: str) -> None:
    # The same blocks Silver links on, so a name found there is found here: the
    # tokens of both forms of a name (`block_tokens()`).
    present = con.execute(
        "SELECT count(*) FROM duckdb_functions() WHERE function_name = 'ubo_block_tokens'"
    ).fetchone()[0]
    if not present:
        con.create_function("ubo_block_tokens", block_tokens, ["VARCHAR"], "VARCHAR[]")
    con.execute(
        """
        INSERT INTO graph_name_blocks
        SELECT DISTINCT t.snapshot_set_id, left(t.token, ?), t.entity_id, t.name, t.name_norm,
            t.kind, e.entity_type
        FROM (
            SELECT *, unnest(ubo_block_tokens(name_norm)) AS token
            FROM silver_entity_names WHERE snapshot_set_id = ?
        ) t
        JOIN silver_entities e ON e.snapshot_set_id = t.snapshot_set_id AND e.id = t.entity_id
        WHERE t.token <> ''
        """,
        [BLOCK_PREFIX_LENGTH, set_id],
    )


def _check(con: duckdb.DuckDBPyConnection, set_id: str) -> None:
    """Refuse a graph whose rows do not fit together. Every later layer assumes they do."""
    checks = {
        "edges with an end that is not a node": """
            SELECT count(*) FROM graph_edges e WHERE e.snapshot_set_id = $1 AND (
                e.upper_id NOT IN (SELECT id FROM graph_nodes WHERE snapshot_set_id = $1)
                OR e.lower_id NOT IN (SELECT id FROM graph_nodes WHERE snapshot_set_id = $1))""",
        "ended edges with an end that is not a node": """
            SELECT count(*) FROM graph_edges_ended e WHERE e.snapshot_set_id = $1 AND (
                e.upper_id NOT IN (SELECT id FROM graph_nodes WHERE snapshot_set_id = $1)
                OR e.lower_id NOT IN (SELECT id FROM graph_nodes WHERE snapshot_set_id = $1))""",
        "relations with an end that is not a node": """
            SELECT count(*) FROM graph_related e WHERE e.snapshot_set_id = $1 AND (
                e.upper_id NOT IN (SELECT id FROM graph_nodes WHERE snapshot_set_id = $1)
                OR e.lower_id NOT IN (SELECT id FROM graph_nodes WHERE snapshot_set_id = $1)
                OR e.upper_id >= e.lower_id)""",
        "designations of an entity that is not a node": """
            SELECT count(*) FROM graph_sanctions s WHERE s.snapshot_set_id = $1 AND (
                s.node_id NOT IN (SELECT id FROM graph_nodes WHERE snapshot_set_id = $1)
                OR s.designated_node_id NOT IN
                    (SELECT id FROM graph_nodes WHERE snapshot_set_id = $1))""",
        "links to an entity that is not a node": """
            SELECT count(*) FROM graph_links l WHERE l.snapshot_set_id = $1
                AND l.linked_node_id NOT IN
                    (SELECT id FROM graph_nodes WHERE snapshot_set_id = $1)""",
    }
    for problem, sql in checks.items():
        found = con.execute(sql, [set_id]).fetchone()[0]
        if found:
            raise GoldError(f"Snapshot set {set_id}: {found} {problem}.")

    for table, (_, key) in _TABLES.items():
        rows, keys = con.execute(
            f"SELECT count(*), count(DISTINCT ({key})) FROM {table} WHERE snapshot_set_id = ?",
            [set_id],
        ).fetchone()
        if rows != keys:
            raise GoldError(
                f"Snapshot set {set_id}: {table} has {rows - keys} rows that share a key ({key})."
            )

    for gold_tables, silver_table in (
        (("graph_nodes",), "silver_entities"),
        (("graph_edges", "graph_related", "graph_edges_ended"), "silver_relationships"),
        (("graph_sanctions",), "silver_sanctions"),
    ):
        gold_table = " and ".join(gold_tables)
        gold_rows = sum(_count(con, table, set_id) for table in gold_tables)
        silver_rows = _count(con, silver_table, set_id)
        if gold_rows != silver_rows:
            raise GoldError(
                f"Snapshot set {set_id}: {gold_table} has {gold_rows} rows,"
                f" {silver_table} has {silver_rows}."
            )
