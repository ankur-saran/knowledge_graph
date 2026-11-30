"""OpenSanctions' sanctions collection: one FollowTheMoney NDJSON file, three datasets.

`os_entities` (the companies, organisations and people), `os_sanctions` (the
`Sanction` records: one designation, on one list) and `os_relationships` (the
links between them), source `opensanctions`. The file is hashed once. Each
dataset holds the records of its schemas and declares the fields its mapper
reads (`pipeline/mappers.py`); records of other schemas (addresses,
identifications) are in no dataset.
"""

from ubo_sentinel.pipeline.loaders.real_base import Column, Format, Kind, RealDataset
from ubo_sentinel.pipeline.mappers import (
    OS_ASSET_SCHEMAS,
    OS_ENTITY_SCHEMAS,
    OS_LINK_SCHEMAS,
    OS_OTHER_LINK_SCHEMAS,
    OS_OTHER_SCHEMAS,
)

SOURCE = "opensanctions"
FILE = "opensanctions_entities"


def _record(*properties: str) -> tuple[Column, ...]:
    """The fields of every FtM record a mapper reads, and the given properties."""
    return (
        Column("id"),
        Column("schema"),
        Column("caption"),
        Column("datasets", kind=Kind.TEXT_LIST),
        # The ids this record had before OpenSanctions merged records into it.
        Column("referents", kind=Kind.TEXT_LIST),
        *(Column(name, within="properties", kind=Kind.TEXT_LIST) for name in properties),
    )


OS_ENTITIES = RealDataset(
    name="os_entities",
    table="bronze_entities",
    source=SOURCE,
    file=FILE,
    format=Format.NDJSON,
    columns=(
        *_record(
            "name",
            "alias",
            "previousName",
            "weakAlias",
            "leiCode",
            "jurisdiction",
            "country",
            # Kept for a registration crosswalk (the proposal "Identifier schemes").
            "registrationNumber",
            "ogrnCode",
            "innCode",
            # A person's dates of birth and nationalities, read as corroborators of a
            # name match (Step 19). A snapshot ingested before holds none.
            "birthDate",
            "nationality",
            "citizenship",
            # A vessel's IMO number and flag, and a vessel's or an aircraft's stated
            # owner and operator (Step 21). A snapshot ingested before holds none.
            "imoNumber",
            "flag",
            "owner",
            "operator",
        ),
        Column("target", kind=Kind.BOOL),
    ),
    key=("id",),
    # Securities are in Bronze; the mapper counts and leaves them.
    select=("schema", frozenset({*OS_ENTITY_SCHEMAS, *OS_OTHER_SCHEMAS})),
)

OS_SANCTIONS = RealDataset(
    name="os_sanctions",
    table="bronze_sanctions",
    source=SOURCE,
    file=FILE,
    format=Format.NDJSON,
    columns=_record(
        "entity", "program", "programId", "listingDate", "startDate", "endDate", "authority"
    ),
    key=("id",),
    select=("schema", frozenset({"Sanction"})),
)

OS_RELATIONSHIPS = RealDataset(
    name="os_relationships",
    table="bronze_relationships",
    source=SOURCE,
    file=FILE,
    format=Format.NDJSON,
    # `person`, `relative` and `associate` are the ends of a `Family` or an
    # `Associate` record (Step 20). A snapshot ingested before holds none, so its
    # family and associate records are filtered as having no ends.
    columns=_record(
        "owner",
        "asset",
        "percentage",
        "director",
        "organization",
        "role",
        "person",
        "relative",
        "associate",
        # A link's period (Step 22). A snapshot ingested before states none.
        "startDate",
        "endDate",
    ),
    key=("id",),
    # Links the graph does not hold (employment, membership, ...) are in Bronze, counted.
    select=("schema", frozenset({*OS_LINK_SCHEMAS, *OS_OTHER_LINK_SCHEMAS})),
)

OS_DATASETS = (OS_ENTITIES, OS_SANCTIONS, OS_RELATIONSHIPS)

# The `address` the companies, organisations and people state (Step 14): the
# same records as `os_entities`, another projection, so that dataset and its
# snapshot are as they were. Separate `Address` records are not read. Optional
# in a real set: context an investigation reads, never the graph.
OS_ADDRESSES = RealDataset(
    name="os_addresses",
    table="bronze_addresses",
    source=SOURCE,
    file=FILE,
    format=Format.NDJSON,
    columns=_record("address", "country"),
    key=("id",),
    # The companies, organisations and people: a vessel's or an aircraft's address
    # is not read (Step 21).
    select=("schema", frozenset(OS_ENTITY_SCHEMAS) - set(OS_ASSET_SCHEMAS)),
)

OS_CONTEXT_DATASETS = (OS_ADDRESSES,)
