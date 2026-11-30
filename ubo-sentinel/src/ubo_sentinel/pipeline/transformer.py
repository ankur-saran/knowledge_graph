"""Bronze -> Silver for one snapshot set.

Stage the set's Bronze rows, group the records that are one entity, link the
entities that only resemble each other, then build edges, designations,
reporting exceptions and set-level gaps. One transaction: all of it or nothing.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import duckdb

from ubo_sentinel import __version__
from ubo_sentinel.models.canonical import canonical_json
from ubo_sentinel.models.engine_config import engine_config
from ubo_sentinel.models.ontology import OntologyConfig
from ubo_sentinel.models.relationship import ended_relationship_id, relationship_id
from ubo_sentinel.models.sanction import sanction_id
from ubo_sentinel.pipeline.bronze import SnapshotSet, rows_digest, transaction
from ubo_sentinel.pipeline.entity_linking import (
    BLOCK_PREFIX_LENGTH,
    KEY_LEI,
    KEY_REGISTRATION,
    KEY_SUCCESSOR_LEI,
    LINK_BLOCK_MAX,
    LINK_CANDIDATE_CAP,
    LINK_FLOOR,
    resolve_groups,
)
from ubo_sentinel.pipeline.jurisdiction import normalise_jurisdiction, normalise_nationality
from ubo_sentinel.pipeline.mappers import (
    FILTERED_TABLE,
    MAPPERS,
    NOTED_TABLE,
    create_stage_tables,
    stage,
)
from ubo_sentinel.pipeline.name_match import block_tokens, normalise_name, similarity_normalised
from ubo_sentinel.pipeline.silver import (
    SILVER_TABLES,
    SilverError,
    create_schema,
    duplicate_keys,
    load_build,
    silver_digest,
)
from ubo_sentinel.pipeline.sources import CONTEXT_DATASETS, SOURCE_RANK, SOURCE_TIE

# Raise this when a change here alters the rows Silver holds for the same Bronze
# rows. A set built by another version is not reused. 5: `CONFLICTING_PCT` (Step 15).
# 6: stakes as ranges and an interest (equity or voting) on every edge (Step 16).
# 7: names transliterated, scored by entity type and blocked under both forms;
# birth dates and nationalities on entities (Step 19). 8: OpenSanctions `Family`
# and `Associate` as RELATED_TO edges, their ends in id order (Step 20). 9: vessels
# and aircraft as entities, an edge whose upper end is one rejected, and stakes
# held as trustee or as a firm member (Step 21). 10: periods on edges and
# designations, and ended edges kept (Step 22).
TRANSFORM_VERSION = 10

REJECT_UNRESOLVED_REF = "UNRESOLVED_REF"
REJECT_SELF_LOOP = "SELF_LOOP_AFTER_MERGE"
# An asset (a vessel, an aircraft) named as an owner or a controller (Step 21).
REJECT_ASSET_AS_OWNER = "ASSET_AS_OWNER"
REJECT_ENDPOINT_LABEL = "ENDPOINT_LABEL"

# The record that describes its entity joined it by nothing but itself.
JOINED_SELF = "SELF"

_PROV = "source, source_record_id, snapshot_id, as_of, confidence"
# A group's provenance as canonical JSON, in the order `sort_provenance` gives
# (source, source_record_id, snapshot_id, as_of). The list is sorted after it is
# gathered, as structs whose fields are in that order, then written with the keys
# in alphabetical order, so `to_json` writes what `canonical_json` would. An
# ORDER BY inside the aggregate sorted every group on its own, and took seconds
# where this takes a fraction of one.
_SUPPORTING_RECORDS = (
    "to_json(list_transform(list_sort(list({'source': source,"
    " 'source_record_id': source_record_id, 'snapshot_id': snapshot_id, 'as_of': as_of,"
    " 'confidence': confidence})), p -> {'as_of': p.as_of, 'confidence': p.confidence,"
    " 'snapshot_id': p.snapshot_id, 'source': p.source, 'source_record_id': p.source_record_id}))"
)

# SQL name -> (Python function, argument types, return type).
_FUNCTIONS = {
    "ubo_normalise_name": (normalise_name, ["VARCHAR"], "VARCHAR"),
    "ubo_jurisdiction": (normalise_jurisdiction, ["VARCHAR"], "VARCHAR"),
    "ubo_nationality": (normalise_nationality, ["VARCHAR"], "VARCHAR"),
    "ubo_similarity_normalised": (
        similarity_normalised,
        ["VARCHAR", "VARCHAR", "VARCHAR"],
        "DOUBLE",
    ),
    "ubo_block_tokens": (block_tokens, ["VARCHAR"], "VARCHAR[]"),
    "ubo_relationship_id": (
        relationship_id,
        ["VARCHAR", "VARCHAR", "VARCHAR", "BOOLEAN", "VARCHAR"],
        "VARCHAR",
    ),
    "ubo_ended_relationship_id": (
        ended_relationship_id,
        ["VARCHAR", "VARCHAR", "VARCHAR", "BOOLEAN", "VARCHAR", "VARCHAR", "VARCHAR"],
        "VARCHAR",
    ),
    "ubo_sanction_id": (sanction_id, ["VARCHAR", "VARCHAR", "VARCHAR"], "VARCHAR"),
}


@dataclass(frozen=True)
class SilverSummary:
    snapshot_set_id: str
    # "built", "rebuilt" or "already built".
    status: str
    # Row counts; `rejects` maps a reason to its count.
    counts: dict[str, Any]
    silver_digest: str


def build_params() -> dict[str, Any]:
    """Everything outside Bronze that decides what Silver holds."""
    return {
        "link_floor": LINK_FLOOR,
        "link_candidate_cap": LINK_CANDIDATE_CAP,
        "link_block_max": LINK_BLOCK_MAX,
        # The `build:` section of `config/engine.yaml` (Step 23): a set built under
        # other values is refused, not reused.
        "engine_config_build": engine_config().build_hash,
        "source_rank": SOURCE_RANK,
        "source_tie": SOURCE_TIE,
        "transform_version": TRANSFORM_VERSION,
    }


def build_silver(
    con: duckdb.DuckDBPyConnection,
    snapshot_set: SnapshotSet,
    ontology: OntologyConfig,
    rebuild: bool = False,
) -> SilverSummary:
    """Build Silver for one snapshot set. Building a built set changes nothing."""
    create_schema(con)
    set_id = snapshot_set.snapshot_set_id
    params = build_params()

    existing = load_build(con, set_id)
    if existing is not None and not rebuild:
        if (existing["engine_version"], existing["params"]) != (__version__, params):
            raise SilverError(
                f"Snapshot set {set_id} was built by engine {existing['engine_version']} with"
                f" {existing['params']}; this is engine {__version__} with {params}."
                " Pass --rebuild to replace it."
            )
        return SilverSummary(set_id, "already built", existing["counts"], existing["silver_digest"])

    register_functions(con)
    # Everything is derived first, into temp tables that mirror Silver
    # (`stg_silver_*`), and only then written to Silver in one transaction. A
    # transaction keeps the rows it creates in its own storage, which DuckDB joins
    # far more slowly: on a registry-sized set the joins of linking took minutes
    # inside it and seconds outside. Temp tables belong to this connection alone,
    # so what is durable is still written all at once or not at all.
    _create_mirrors(con)
    _stage(con, snapshot_set)
    refused = _resolve_entities(con, set_id)
    _write_entities(con, set_id)
    _write_links(con, set_id, refused)
    _write_relationships(con, set_id, ontology)
    _write_sanctions(con, set_id)
    _write_reporting_exceptions(con, set_id)
    _write_gaps(con, set_id)
    duplicates = duplicate_keys(con, set_id, read_from=MIRRORS)
    if duplicates:
        raise SilverError(f"Snapshot set {set_id}: {'; '.join(duplicates)}.")
    counts = _counts(con, set_id)
    digest = silver_digest(con, set_id, read_from=MIRRORS)

    # A rebuild replaces the set's rows in the same transaction that writes them.
    with transaction(con):
        if existing is not None:
            for table in (*SILVER_TABLES, "silver_builds"):
                con.execute(f"DELETE FROM {table} WHERE snapshot_set_id = ?", [set_id])
        for table in SILVER_TABLES:
            con.execute(f"INSERT INTO {table} SELECT * FROM {MIRRORS[table]}")
        con.execute(
            "INSERT INTO silver_builds VALUES (?, ?, ?, ?, ?, ?)",
            [
                set_id,
                __version__,
                canonical_json(params).decode("utf-8"),
                canonical_json(counts).decode("utf-8"),
                digest,
                datetime.now(UTC).replace(tzinfo=None),
            ],
        )
    return SilverSummary(set_id, "rebuilt" if existing else "built", counts, digest)


# Silver table -> the temp table its rows are derived into.
MIRRORS = {table: f"stg_{table}" for table in SILVER_TABLES}


def _create_mirrors(con: duckdb.DuckDBPyConnection) -> None:
    """Empty temp tables with the columns of each Silver table."""
    for table, mirror in MIRRORS.items():
        con.execute(f"CREATE OR REPLACE TEMP TABLE {mirror} AS SELECT * FROM {table} LIMIT 0")


# Functions that may return NULL (a value that is not a country is no country), or
# that read a NULL argument (an ended edge's open start).
_NULLABLE = ("ubo_jurisdiction", "ubo_nationality", "ubo_ended_relationship_id")


def register_functions(con: duckdb.DuckDBPyConnection) -> None:
    """Let SQL call the one name scorer and the one definition of each id."""
    present = {
        name
        for (name,) in con.execute(
            "SELECT function_name FROM duckdb_functions() WHERE function_name LIKE 'ubo_%'"
        ).fetchall()
    }
    for name, (function, arguments, result) in _FUNCTIONS.items():
        if name not in present:
            # A source's jurisdiction that is not a country code ("United Arab
            # Emirates") is no jurisdiction: the function may return NULL.
            nulls = "special" if name in _NULLABLE else "default"
            con.create_function(name, function, arguments, result, null_handling=nulls)


# --- a. verify and stage ----------------------------------------------------------------


def _stage(con: duckdb.DuckDBPyConnection, snapshot_set: SnapshotSet) -> None:
    create_stage_tables(con)
    for dataset, snapshot_id in snapshot_set.snapshot_ids.items():
        # Context (Step 14's addresses) is derived after Gold, never into Silver.
        if dataset in CONTEXT_DATASETS:
            continue
        if dataset not in MAPPERS:
            raise SilverError(f"No mapper for dataset '{dataset}'.")
        table, recorded = con.execute(
            "SELECT table_name, rows_digest FROM bronze_snapshots WHERE snapshot_id = ?",
            [snapshot_id],
        ).fetchone()
        if rows_digest(con, table, snapshot_id) != recorded:
            raise SilverError(
                f"Snapshot {snapshot_id} ({dataset}): the rows in {table} are not the rows"
                " that were ingested."
            )
        stage(con, dataset, table, snapshot_id)

    unknown = con.execute(
        "SELECT DISTINCT source FROM stg_entities WHERE source NOT IN (SELECT unnest(?))"
        " ORDER BY source",
        [list(SOURCE_RANK)],
    ).fetchall()
    if unknown:
        raise SilverError(
            f"Sources {[source for (source,) in unknown]} have no rank in pipeline/sources.py."
        )


# --- b. exact resolution ----------------------------------------------------------------


def _resolve_entities(con: duckdb.DuckDBPyConnection, set_id: str) -> list[tuple[str, str, str]]:
    """Fill `stg_members` (one row per record, with its entity) and the xref.

    Returns the registration joins that the merge guard refused.
    """
    con.execute(
        "CREATE OR REPLACE TEMP TABLE stg_records AS"
        " SELECT *, source || ':' || source_record_id AS ref FROM stg_entities"
    )
    shared_keys = con.execute(
        f"""
        SELECT kind, key, list(ref ORDER BY ref) FROM (
            SELECT ref, '{KEY_LEI}' AS kind, lei AS key FROM stg_records WHERE lei IS NOT NULL
            UNION ALL
            SELECT ref, '{KEY_REGISTRATION}',
                   registration_authority_id || chr(31) || registration_number
            FROM stg_records
            WHERE registration_authority_id IS NOT NULL AND registration_number IS NOT NULL
            UNION ALL
            -- A duplicate or merged LEI's record, with the record of the LEI that replaced it.
            SELECT ref, '{KEY_SUCCESSOR_LEI}', successor_lei FROM stg_records
            WHERE successor_lei IS NOT NULL
            UNION ALL
            SELECT ref, '{KEY_SUCCESSOR_LEI}', lei FROM stg_records
            WHERE lei IN (SELECT successor_lei FROM stg_records)
        )
        GROUP BY kind, key HAVING count(*) > 1
        ORDER BY kind, key
        """
    ).fetchall()
    involved = sorted({ref for _, _, refs in shared_keys for ref in refs})
    attributes = {
        ref: (lei, entity_type)
        for ref, lei, entity_type in con.execute(
            "SELECT ref, lei, entity_type FROM stg_records WHERE ref IN (SELECT unnest(?))",
            [involved],
        ).fetchall()
    }
    roots, refused = resolve_groups(shared_keys, attributes)

    con.execute("CREATE OR REPLACE TEMP TABLE stg_roots (ref TEXT, root TEXT)")
    if roots:
        con.executemany("INSERT INTO stg_roots VALUES (?, ?)", list(roots.items()))
    con.execute(
        "CREATE OR REPLACE TEMP TABLE stg_source_rank"
        " (source TEXT, source_rank INTEGER, source_tie INTEGER)"
    )
    con.executemany(
        "INSERT INTO stg_source_rank VALUES (?, ?, ?)",
        [(source, rank, SOURCE_TIE.get(source, 0)) for source, rank in SOURCE_RANK.items()],
    )

    # The id is `entity_id()` of the LEI that stands: the smallest LEI of a member
    # that names no successor, else the smallest LEI, else the smallest member id.
    # `pos` 1 is the record that describes the entity: a registry before a list,
    # a record whose LEI stands before one it replaced, then the newest.
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE stg_members AS
        WITH grouped AS (
            SELECT r.*, coalesce(g.root, r.ref) AS root, k.source_rank, k.source_tie
            FROM stg_records r
            LEFT JOIN stg_roots g ON g.ref = r.ref
            JOIN stg_source_rank k ON k.source = r.source
        ), placed AS (
            SELECT *,
                coalesce('lei:' || min(lei) FILTER (WHERE successor_lei IS NULL)
                             OVER (PARTITION BY root),
                         'lei:' || min(lei) OVER (PARTITION BY root),
                         min(ref) OVER (PARTITION BY root)) AS entity_id,
                row_number() OVER (
                    PARTITION BY root
                    ORDER BY source_rank, source_tie, successor_lei IS NOT NULL, as_of DESC,
                        ref
                ) AS pos,
                count(*) OVER (PARTITION BY root, lei) AS same_lei
            FROM grouped
        )
        SELECT *,
            CASE WHEN pos = 1 THEN '{JOINED_SELF}'
                 WHEN lei IS NOT NULL AND 'lei:' || lei <> entity_id
                     THEN '{KEY_SUCCESSOR_LEI}'
                 WHEN lei IS NOT NULL AND same_lei > 1 THEN '{KEY_LEI}'
                 ELSE '{KEY_REGISTRATION}' END AS joined_by
        FROM placed
        """
    )
    con.execute(
        "INSERT INTO stg_silver_entity_xref"
        " SELECT ?, source, source_record_id, snapshot_id, entity_id, joined_by, pos = 1"
        " FROM stg_members",
        [set_id],
    )
    return refused


def _write_entities(con: duckdb.DuckDBPyConnection, set_id: str) -> None:
    # A field comes from the describing record, or from the next member that has it.
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE stg_entity AS
        SELECT entity_id,
            arg_min(lei, pos) FILTER (WHERE lei IS NOT NULL) AS lei,
            arg_min(registration_authority_id, pos)
                FILTER (WHERE registration_number IS NOT NULL) AS registration_authority_id,
            arg_min(registration_number, pos)
                FILTER (WHERE registration_number IS NOT NULL) AS registration_number,
            arg_min(legal_name, pos) AS legal_name,
            arg_min(jurisdiction, pos) FILTER (WHERE jurisdiction IS NOT NULL)
                AS jurisdiction,
            arg_min(status, pos) AS status,
            -- A registry says what state an LEI is in; a list only states the LEI.
            arg_min(lei_status, pos) FILTER (WHERE lei_status IS NOT NULL) AS lei_status,
            arg_min(entity_type, pos) AS entity_type,
            -- What any member states: a person's dates of birth and nationalities.
            list_sort(list_distinct(flatten(list(birth_dates)))) AS birth_dates,
            list_sort(list_distinct(flatten(list(nationalities)))) AS nationalities,
            arg_min(source, pos) AS source,
            arg_min(source_record_id, pos) AS source_record_id,
            arg_min(snapshot_id, pos) AS snapshot_id,
            arg_min(as_of, pos) AS as_of,
            arg_min(confidence, pos) AS confidence,
            {_SUPPORTING_RECORDS} AS supporting_records
        FROM stg_members GROUP BY entity_id
        """
    )
    con.execute(
        """
        INSERT INTO stg_silver_entity_names
        SELECT ?, n.entity_id, n.name, ubo_normalise_name(n.name),
               CASE WHEN n.name = e.legal_name THEN 'legal_name' ELSE 'alias' END
        FROM (
            SELECT DISTINCT entity_id, name FROM (
                SELECT entity_id, legal_name AS name FROM stg_members
                UNION ALL
                SELECT entity_id, unnest(aliases) FROM stg_members
            )
        ) n JOIN stg_entity e ON e.entity_id = n.entity_id
        """,
        [set_id],
    )
    con.execute(
        f"""
        INSERT INTO stg_silver_entities
        SELECT ?, e.entity_id, e.lei, e.registration_authority_id, e.registration_number,
            e.legal_name, coalesce(a.aliases, CAST([] AS TEXT[])), e.jurisdiction, e.status,
            e.lei_status, e.entity_type, e.birth_dates, e.nationalities, r.repex_reason,
            {", ".join(f"e.{c.strip()}" for c in _PROV.split(","))},
            e.supporting_records
        FROM stg_entity e
        LEFT JOIN (
            SELECT entity_id, list(name ORDER BY name) AS aliases
            FROM stg_silver_entity_names WHERE snapshot_set_id = ? AND kind = 'alias'
            GROUP BY entity_id
        ) a ON a.entity_id = e.entity_id
        LEFT JOIN (
            SELECT m.entity_id,
                array_to_string(
                    list_sort(list_distinct(list(x.category || ':' || x.reason))), '; '
                ) AS repex_reason
            FROM stg_repex x JOIN stg_members m ON m.ref = x.entity_ref
            GROUP BY m.entity_id
        ) r ON r.entity_id = e.entity_id
        """,
        [set_id, set_id],
    )


# --- c. links ---------------------------------------------------------------------------


def _write_links(
    con: duckdb.DuckDBPyConnection, set_id: str, refused: list[tuple[str, str, str]]
) -> None:
    # A refused merge is still a shared identifier: link the two entities at full confidence.
    con.execute("CREATE OR REPLACE TEMP TABLE stg_refused (ref_a TEXT, ref_b TEXT, kind TEXT)")
    if refused:
        con.executemany("INSERT INTO stg_refused VALUES (?, ?, ?)", refused)
    con.execute(
        """
        INSERT INTO stg_silver_entity_links
        SELECT ?, a_id, b_id, min(kind), 1.0, any_value(name_a), any_value(name_b)
        FROM (
            SELECT least(a.entity_id, b.entity_id) AS a_id,
                   greatest(a.entity_id, b.entity_id) AS b_id, x.kind,
                   CASE WHEN a.entity_id < b.entity_id THEN ea.legal_name ELSE eb.legal_name END
                       AS name_a,
                   CASE WHEN a.entity_id < b.entity_id THEN eb.legal_name ELSE ea.legal_name END
                       AS name_b
            FROM stg_refused x
            JOIN stg_members a ON a.ref = x.ref_a
            JOIN stg_members b ON b.ref = x.ref_b
            JOIN stg_entity ea ON ea.entity_id = a.entity_id
            JOIN stg_entity eb ON eb.entity_id = b.entity_id
            WHERE a.entity_id <> b.entity_id
        )
        GROUP BY a_id, b_id
        """,
        [set_id],
    )

    # Names are compared only within a block: a shared word prefix, among names
    # of entities of one type. Never linked: two entities that both have an LEI
    # (different entities whatever their names), two whose jurisdictions differ,
    # and two described by records of one source (a source's own duplicates are
    # its own to resolve). So every pair has an entity without an LEI, and the
    # search starts from those, each name trying its rarest blocks first
    # (`LINK_CANDIDATE_CAP`, `LINK_BLOCK_MAX`). A name's tokens are those of both
    # its forms (`block_tokens()`): "Al Rashid" is blocked under "alra" too.
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE stg_blocks AS
        SELECT DISTINCT t.entity_id, t.name, t.name_norm, e.entity_type,
               left(t.token, ?) AS block
        FROM (
            SELECT entity_id, name, name_norm, unnest(ubo_block_tokens(name_norm)) AS token
            FROM stg_silver_entity_names WHERE snapshot_set_id = ?
        ) t
        JOIN stg_entity e ON e.entity_id = t.entity_id
        WHERE t.token <> ''
        """,
        [BLOCK_PREFIX_LENGTH, set_id],
    )
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE stg_block_sizes AS
        SELECT entity_type, block, count(*) AS size FROM stg_blocks GROUP BY entity_type, block
        """
    )
    # Each name of an entity without an LEI, and the blocks it tries: the rarest
    # first, while the names in hand stay within the cap. The first block is
    # tried whatever its size, unless it is over `LINK_BLOCK_MAX`.
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE stg_probes AS
        WITH probes AS (
            SELECT b.entity_id, b.name, b.entity_type, b.block, z.size
            FROM stg_blocks b
            JOIN stg_entity e ON e.entity_id = b.entity_id AND e.lei IS NULL
            JOIN stg_block_sizes z ON z.entity_type = b.entity_type AND z.block = b.block
        ), ranked AS (
            SELECT *, coalesce(sum(size) OVER (
                PARTITION BY entity_id, name ORDER BY size, block
                ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
            ), 0) AS in_hand
            FROM probes
        )
        SELECT *, size <= ? AND (in_hand = 0 OR in_hand + size <= ?) AS tried FROM ranked
        """,
        [LINK_BLOCK_MAX, LINK_CANDIDATE_CAP],
    )
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE stg_link_pairs AS
        SELECT DISTINCT
            least(p.entity_id, b.entity_id) AS a_id,
            greatest(p.entity_id, b.entity_id) AS b_id,
            CASE WHEN p.entity_id < b.entity_id THEN pn.name ELSE b.name END AS name_a,
            CASE WHEN p.entity_id < b.entity_id THEN b.name ELSE pn.name END AS name_b,
            CASE WHEN p.entity_id < b.entity_id THEN pn.name_norm ELSE b.name_norm END AS norm_a,
            CASE WHEN p.entity_id < b.entity_id THEN b.name_norm ELSE pn.name_norm END AS norm_b,
            p.entity_type
        FROM stg_probes p
        JOIN stg_blocks pn
            ON pn.entity_id = p.entity_id AND pn.name = p.name AND pn.block = p.block
        JOIN stg_blocks b
            ON b.entity_type = p.entity_type AND b.block = p.block AND b.entity_id <> p.entity_id
        JOIN stg_entity ea ON ea.entity_id = p.entity_id
        JOIN stg_entity eb ON eb.entity_id = b.entity_id
        WHERE p.tried
          AND ea.source <> eb.source
          AND (ea.jurisdiction IS NULL OR eb.jurisdiction IS NULL
               OR ea.jurisdiction = eb.jurisdiction)
        """
    )
    # Each pair of normalised names is scored once per entity type, by the one scorer.
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE stg_link_scores AS
        SELECT norm_a, norm_b, entity_type,
               ubo_similarity_normalised(norm_a, norm_b, entity_type) AS score
        FROM (SELECT DISTINCT norm_a, norm_b, entity_type FROM stg_link_pairs)
        """
    )
    con.execute(
        """
        INSERT INTO stg_silver_entity_links
        WITH best AS (
            SELECT p.a_id, p.b_id, p.name_a, p.name_b, s.score, row_number() OVER (
                PARTITION BY p.a_id, p.b_id ORDER BY s.score DESC, p.name_a, p.name_b
            ) AS rn
            FROM stg_link_pairs p
            JOIN stg_link_scores s
                ON s.norm_a = p.norm_a AND s.norm_b = p.norm_b AND s.entity_type = p.entity_type
        )
        SELECT ?, a_id, b_id, 'FUZZY_NAME', score, name_a, name_b
        FROM best
        WHERE rn = 1 AND score >= ?
          AND NOT EXISTS (
              SELECT 1 FROM stg_silver_entity_links l
              WHERE l.snapshot_set_id = ? AND l.entity_id_a = a_id AND l.entity_id_b = b_id
          )
        """,
        [set_id, LINK_FLOOR, set_id],
    )


# --- d. edges ---------------------------------------------------------------------------


def _write_relationships(
    con: duckdb.DuckDBPyConnection, set_id: str, ontology: OntologyConfig
) -> None:
    con.execute(
        "CREATE OR REPLACE TEMP TABLE stg_edge_rules (rel_type TEXT, side TEXT, label TEXT)"
    )
    con.executemany(
        "INSERT INTO stg_edge_rules VALUES (?, ?, ?)",
        [
            (rel_type, side, label)
            for rel_type, spec in ontology.edge_types.items()
            for side, end in (("subject", spec.subject), ("object", spec.object))
            for label in end.labels
        ],
    )
    # A RELATED_TO edge has no direction: its ends are put in id order, so two
    # records that name the pair either way round are one edge.
    swap = "(r.rel_type = 'RELATED_TO' AND o.entity_id < s.entity_id)"
    # The upper end of an edge: the owner, the controller, or the parent (the object
    # of a CONSOLIDATED_BY edge). An asset there is never an edge of the graph.
    upper_type = (
        "CASE WHEN r.rel_type = 'CONSOLIDATED_BY' THEN oe.entity_type ELSE se.entity_type END"
    )
    assets = ", ".join(repr(label) for label in sorted(ontology.asset_labels)) or "NULL"
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE stg_edges AS
        SELECT r.*,
            CASE WHEN {swap} THEN o.entity_id ELSE s.entity_id END AS subject_id,
            CASE WHEN {swap} THEN s.entity_id ELSE o.entity_id END AS object_id,
            CASE
                WHEN s.entity_id IS NULL OR o.entity_id IS NULL THEN '{REJECT_UNRESOLVED_REF}'
                WHEN s.entity_id = o.entity_id THEN '{REJECT_SELF_LOOP}'
                WHEN {upper_type} IN ({assets}) THEN '{REJECT_ASSET_AS_OWNER}'
                WHEN rs.label IS NULL OR ro.label IS NULL THEN '{REJECT_ENDPOINT_LABEL}'
            END AS reject,
            CASE
                WHEN s.entity_id IS NULL OR o.entity_id IS NULL THEN concat_ws(', ',
                    CASE WHEN s.entity_id IS NULL THEN r.subject_ref END,
                    CASE WHEN o.entity_id IS NULL THEN r.object_ref END)
                WHEN s.entity_id = o.entity_id THEN s.entity_id
                ELSE se.entity_type || ' ' || r.rel_type || ' ' || oe.entity_type
            END AS reject_detail
        FROM stg_relationships r
        LEFT JOIN stg_members s ON s.ref = r.subject_ref
        LEFT JOIN stg_members o ON o.ref = r.object_ref
        LEFT JOIN stg_entity se ON se.entity_id = s.entity_id
        LEFT JOIN stg_entity oe ON oe.entity_id = o.entity_id
        LEFT JOIN stg_edge_rules rs
            ON rs.rel_type = r.rel_type AND rs.side = 'subject' AND rs.label = se.entity_type
        LEFT JOIN stg_edge_rules ro
            ON ro.rel_type = r.rel_type AND ro.side = 'object' AND ro.label = oe.entity_type
        """
    )
    con.execute(
        f"INSERT INTO stg_silver_rejects SELECT ?, dataset, reject, reject_detail, {_PROV}"
        " FROM stg_edges WHERE reject IS NOT NULL",
        [set_id],
    )
    # One edge per id. The newest record that states a stake (a point or a range)
    # decides it; a later record without one does not erase a known stake. A
    # voting stake is another edge than the equity stake of the same pair. A
    # record no longer in force on its `as_of` is an ended edge (Step 22), whose
    # id holds its period: never the edge in force, and one per period. An edge
    # in force is in force from the earliest start its records state (none, when
    # one states none) to the latest end, the cautious side.
    con.execute(
        f"""
        INSERT INTO stg_silver_relationships
        WITH keys AS (
            -- Each id is computed once, whatever the number of records of the edge.
            SELECT *, CASE WHEN is_current
                THEN ubo_relationship_id(subject_id, object_id, rel_type, is_ultimate, interest)
                ELSE ubo_ended_relationship_id(subject_id, object_id, rel_type, is_ultimate,
                    interest, CAST(key_from AS VARCHAR), CAST(key_to AS VARCHAR))
                END AS id
            FROM (
                SELECT DISTINCT subject_id, object_id, rel_type, is_ultimate, interest,
                    is_current, CASE WHEN NOT is_current THEN valid_from END AS key_from,
                    CASE WHEN NOT is_current THEN valid_to END AS key_to
                FROM stg_edges WHERE reject IS NULL
            )
        ), accepted AS (
            SELECT e.*, k.id
            FROM stg_edges e
            JOIN keys k ON k.subject_id = e.subject_id AND k.object_id = e.object_id
                AND k.rel_type = e.rel_type AND k.is_ultimate = e.is_ultimate
                AND k.interest = e.interest AND k.is_current = e.is_current
                AND (e.is_current OR (k.key_from IS NOT DISTINCT FROM e.valid_from
                    AND k.key_to IS NOT DISTINCT FROM e.valid_to))
            WHERE e.reject IS NULL
        ), periods AS (
            SELECT id,
                CASE WHEN count(*) FILTER (WHERE valid_from IS NULL) = 0 THEN min(valid_from) END
                    AS valid_from,
                CASE WHEN count(*) FILTER (WHERE valid_to IS NULL) = 0 THEN max(valid_to) END
                    AS valid_to,
                bool_or(is_current) AS is_current
            FROM accepted GROUP BY id
        ), ranked AS (
            SELECT *, row_number() OVER (
                PARTITION BY id
                ORDER BY (pct_high IS NULL), as_of DESC, confidence DESC, source, source_record_id,
                    -- One record may state an edge twice (a PSC's natures): the larger stake,
                    -- and of two equal stakes the one held as trustee (its gap is shown).
                    pct_high DESC NULLS LAST, pct_low DESC NULLS LAST, pct_bounds,
                    (basis = 'as_trustee') DESC, basis
            ) AS rn FROM accepted
        ), supporting AS (
            SELECT id, {_SUPPORTING_RECORDS} AS supporting_records
            FROM accepted GROUP BY id
        )
        SELECT ?, w.id, w.subject_id, w.object_id, w.rel_type, w.pct,
            w.pct_low, w.pct_high, w.pct_bounds, w.interest, w.basis, w.is_ultimate,
            p.valid_from, p.valid_to, p.is_current,
            {", ".join(f"w.{c.strip()}" for c in _PROV.split(","))}, s.supporting_records
        FROM ranked w JOIN supporting s ON s.id = w.id JOIN periods p ON p.id = w.id
        WHERE w.rn = 1
        """,
        [set_id],
    )


# --- e. designations --------------------------------------------------------------------


def _write_sanctions(con: duckdb.DuckDBPyConnection, set_id: str) -> None:
    con.execute(
        "CREATE OR REPLACE TEMP TABLE stg_designations AS"
        " SELECT d.*, m.entity_id, m.joined_by"
        " FROM stg_sanctions d LEFT JOIN stg_members m ON m.ref = d.entity_ref"
    )
    con.execute(
        f"INSERT INTO stg_silver_rejects"
        f" SELECT ?, dataset, '{REJECT_UNRESOLVED_REF}', entity_ref, {_PROV}"
        " FROM stg_designations WHERE entity_id IS NULL",
        [set_id],
    )
    # A designation reaches the entity its record belongs to, and each entity
    # linked to that one, one link away and no further. `entity_id` here is the
    # designated entity; `reached_id` is the entity the row is for.
    con.execute(
        f"""
        INSERT INTO stg_silver_sanctions
        WITH reached AS (
            SELECT d.*, d.entity_id AS reached_id,
                CASE WHEN d.joined_by = '{JOINED_SELF}' THEN 'DIRECT' ELSE d.joined_by END
                    AS match_type,
                1.0 AS match_confidence
            FROM stg_designations d WHERE d.entity_id IS NOT NULL
            UNION ALL
            SELECT d.*,
                CASE WHEN l.entity_id_a = d.entity_id THEN l.entity_id_b ELSE l.entity_id_a END,
                l.match_type, l.confidence
            FROM stg_designations d
            JOIN (
                SELECT entity_id_a AS end_id, entity_id_a, entity_id_b, match_type, confidence
                FROM stg_silver_entity_links WHERE snapshot_set_id = ?
                UNION ALL
                SELECT entity_id_b, entity_id_a, entity_id_b, match_type, confidence
                FROM stg_silver_entity_links WHERE snapshot_set_id = ?
            ) l ON l.end_id = d.entity_id
        )
        SELECT ?, ubo_sanction_id(source, source_record_id, reached_id), reached_id, entity_id,
            program, list_date, list_source, is_active, start_date, end_date, match_type,
            match_confidence, {_PROV}
        FROM reached
        """,
        [set_id, set_id, set_id],
    )


# --- f. reporting exceptions ------------------------------------------------------------


def _write_reporting_exceptions(con: duckdb.DuckDBPyConnection, set_id: str) -> None:
    con.execute(
        f"INSERT INTO stg_silver_rejects"
        f" SELECT ?, x.dataset, '{REJECT_UNRESOLVED_REF}', x.entity_ref,"
        f" {', '.join(f'x.{c.strip()}' for c in _PROV.split(','))}"
        " FROM stg_repex x LEFT JOIN stg_members m ON m.ref = x.entity_ref"
        " WHERE m.entity_id IS NULL",
        [set_id],
    )
    con.execute(
        f"INSERT INTO stg_silver_reporting_exceptions"
        f" SELECT ?, m.entity_id, x.category, x.reason,"
        f" {', '.join(f'x.{c.strip()}' for c in _PROV.split(','))}"
        " FROM stg_repex x JOIN stg_members m ON m.ref = x.entity_ref",
        [set_id],
    )


# --- g. set-level gaps ------------------------------------------------------------------


def _write_gaps(con: duckdb.DuckDBPyConnection, set_id: str) -> None:
    # Computed over the whole set: a screen sees only part of the graph.
    con.execute(
        f"""
        INSERT INTO stg_silver_gaps
        SELECT ?, 'PCT_SUM_OVER_100', e.id, to_json({{'sum_pct': CAST(t.total AS VARCHAR)}}),
            {", ".join(f"e.{c.strip()}" for c in _PROV.split(","))}
        FROM (
            SELECT object_id, CAST(sum(pct) AS DECIMAL(18,4)) AS total
            FROM stg_silver_relationships
            WHERE snapshot_set_id = ? AND rel_type = 'OWNS' AND pct IS NOT NULL AND is_current
            GROUP BY object_id HAVING sum(pct) > 100
        ) t JOIN stg_silver_entities e ON e.snapshot_set_id = ? AND e.id = t.object_id
        """,
        [set_id, set_id, set_id],
    )
    # Records of one edge that state different stakes: the newest decides the edge
    # (`_write_relationships`), and the disagreement is a gap on the asset, so it
    # is never settled silently. One row per asset, naming each edge. A stake is
    # written as its figure, a range as its bounds (`(25.0000,50.0000]`), so two
    # points are listed as they were before ranges.
    con.execute(
        f"""
        INSERT INTO stg_silver_gaps
        WITH stated AS (
            SELECT *, CASE WHEN pct IS NOT NULL THEN CAST(pct AS VARCHAR)
                ELSE left(pct_bounds, 1) || CAST(pct_low AS VARCHAR) || ','
                    || CAST(pct_high AS VARCHAR) || right(pct_bounds, 1) END AS stake
            -- Records of an edge in force: an ended stake is history, not a disagreement.
            FROM stg_edges WHERE reject IS NULL AND pct_high IS NOT NULL AND is_current
        ), conflicts AS (
            SELECT subject_id, object_id, rel_type, is_ultimate, interest,
                list_sort(list(DISTINCT stake)) AS pcts
            FROM stated
            GROUP BY subject_id, object_id, rel_type, is_ultimate, interest
            HAVING count(DISTINCT stake) > 1
        ), edges AS (
            SELECT r.*,
                row_number() OVER (PARTITION BY r.object_id ORDER BY r.id) AS rn,
                list({{'edge_id': r.id, 'pcts': c.pcts}}) OVER (
                    PARTITION BY r.object_id ORDER BY r.id
                    ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
                ) AS found
            FROM conflicts c JOIN stg_silver_relationships r
                ON r.snapshot_set_id = ? AND r.is_current AND r.subject_id = c.subject_id
                AND r.object_id = c.object_id AND r.rel_type = c.rel_type
                AND r.is_ultimate = c.is_ultimate AND r.interest = c.interest
        )
        SELECT ?, 'CONFLICTING_PCT', object_id, to_json({{'edges': found}}), {_PROV}
        FROM edges WHERE rn = 1
        """,
        [set_id, set_id],
    )


# --- h. summary -------------------------------------------------------------------------


def _counts(con: duckdb.DuckDBPyConnection, set_id: str) -> dict[str, Any]:
    def count(table: str, where: str = "") -> int:
        """Rows of a Silver table of this set, or of a staging table; `where` is a condition."""
        sql = f"SELECT count(*) FROM {table}"
        if table.startswith("silver_"):
            condition = f"AND {where}" if where else ""
            return con.execute(f"{sql} WHERE snapshot_set_id = ? {condition}", [set_id]).fetchone()[
                0
            ]
        return con.execute(f"{sql} WHERE {where}" if where else sql).fetchone()[0]

    rejects = con.execute(
        "SELECT reason, count(*) FROM stg_silver_rejects WHERE snapshot_set_id = ?"
        " GROUP BY reason ORDER BY reason",
        [set_id],
    ).fetchall()
    filtered: dict[str, dict[str, int]] = {}
    for dataset, reason, n in con.execute(
        f"SELECT dataset, reason, sum(n) FROM {FILTERED_TABLE} GROUP BY ALL ORDER BY ALL"
    ).fetchall():
        filtered.setdefault(dataset, {})[reason] = int(n)
    noted: dict[str, dict[str, int]] = {}
    for dataset, note, n in con.execute(
        f"SELECT dataset, note, sum(n) FROM {NOTED_TABLE} GROUP BY ALL ORDER BY ALL"
    ).fetchall():
        noted.setdefault(dataset, {})[note] = int(n)
    return {
        "entity_records": count("stg_entities"),
        "entities": count("stg_silver_entities"),
        "merged_records": count("stg_silver_entity_xref", "NOT is_primary"),
        "names": count("stg_silver_entity_names"),
        "links": count("stg_silver_entity_links"),
        # Blocks a name did not try (`LINK_CANDIDATE_CAP`, `LINK_BLOCK_MAX`).
        "link_blocks_skipped": count("stg_probes", "NOT tried"),
        "relationship_records": count("stg_relationships"),
        "relationships": count("stg_silver_relationships"),
        # Of them, the edges no longer in force on their record's `as_of` (Step 22).
        "ended_relationships": count("stg_silver_relationships", "NOT is_current"),
        "designations": count("stg_sanctions"),
        "sanctions": count("stg_silver_sanctions"),
        "reporting_exceptions": count("stg_silver_reporting_exceptions"),
        "gaps": count("stg_silver_gaps"),
        "rejects": dict(rejects),
        # Records a mapper did not stage (an ended relationship, an unsupported
        # type), by dataset and reason. Bronze keeps them.
        "filtered": filtered,
        # Rows a mapper staged and noted, by dataset and note (a PSC held as a
        # trustee or a firm member: mapped as its plain form until Step 21).
        "noted": noted,
        # Values a source gave that could not be read, by field. The record is kept
        # with the field empty.
        "unreadable": {
            "jurisdiction": count(
                "stg_entities", "jurisdiction IS NULL AND jurisdiction_raw IS NOT NULL"
            ),
            "lei_status": count(
                "stg_entities", "lei_status IS NULL AND lei_status_raw IS NOT NULL"
            ),
            # An ownership share written in words ("majority"): the edge has no percentage.
            "pct": count("stg_relationships", "pct_high IS NULL AND pct_raw IS NOT NULL"),
        },
    }
