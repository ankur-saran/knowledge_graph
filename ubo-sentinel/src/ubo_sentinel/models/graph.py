"""What the query API returns: a subgraph around one entity, and the matches on it."""

from datetime import date
from typing import Any, Literal, Self

import networkx as nx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ubo_sentinel.models.entity import Entity, EntityStatus, EntityType
from ubo_sentinel.models.evidence import GapCode
from ubo_sentinel.models.provenance import Confidence, NonEmptyStr, Provenance
from ubo_sentinel.models.relationship import Relationship
from ubo_sentinel.models.reporting_exception import ReportingException
from ubo_sentinel.models.sanction import MatchType, Sanction

# How a query reached a candidate. Identifiers come before names.
ResolveType = Literal["LEI", "REGISTRATION", "NAME_EXACT", "NAME_FUZZY"]

RepexRecord = ReportingException

# What a name match is corroborated by (Step 19): the attributes both records may state.
Corroborator = Literal["birth_year", "jurisdiction", "nationality"]
CORROBORATORS: tuple[Corroborator, ...] = ("birth_year", "jurisdiction", "nationality")
# Both records state it and it is the same (for a list, one value in common);
# both state it and it differs; or one of them does not state it.
Corroboration = Literal["AGREE", "CONFLICT", "UNSTATED"]


def compare(a: set[str], b: set[str]) -> Corroboration:
    """How two records' values of one attribute bear on whether they are one party."""
    if not a or not b:
        return "UNSTATED"
    return "AGREE" if a & b else "CONFLICT"


def corroboration(a: Entity, b: Entity) -> dict[Corroborator, Corroboration]:
    """For each corroborator, whether entity `a` and entity `b` agree on it."""
    return {
        "birth_year": compare(a.birth_years, b.birth_years),
        "jurisdiction": compare(
            {a.jurisdiction} - {None},
            {b.jurisdiction} - {None},  # type: ignore[arg-type]
        ),
        "nationality": compare(set(a.nationalities), set(b.nationalities)),
    }


def unstated() -> dict[Corroborator, Corroboration]:
    return dict.fromkeys(CORROBORATORS, "UNSTATED")  # type: ignore[return-value]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SetGap(_Model):
    """A gap that belongs to the snapshot set, not to one screen."""

    code: GapCode
    # A node id or an edge id.
    subject_id: NonEmptyStr
    detail: dict[str, Any] = {}
    provenance: Provenance


class EntityLink(_Model):
    """Another entity that may be the same one as `node_id`. The two are never merged."""

    node_id: NonEmptyStr
    linked_node_id: NonEmptyStr
    match_type: MatchType
    confidence: Confidence
    linked_name: NonEmptyStr
    # True when the linked entity has owners or controllers of its own: ownership
    # that a subgraph around `node_id` does not show.
    linked_has_upstream: bool


class AffectedEntity(_Model):
    """An entity that a change at `origin_id` could reach, and in how few hops down."""

    entity_id: NonEmptyStr
    origin_id: NonEmptyStr
    hops: int = Field(ge=0)


class CandidateLink(_Model):
    """Another candidate of the same query that may be the same entity as this one."""

    entity_id: NonEmptyStr
    confidence: Confidence


class EntityMatch(_Model):
    """A candidate for a query, with what an analyst needs to pick one."""

    entity_id: NonEmptyStr
    confidence: Confidence
    match_type: ResolveType
    legal_name: NonEmptyStr
    # The name or alias the query matched.
    matched_name: NonEmptyStr
    jurisdiction: str | None = None
    entity_type: EntityType
    status: EntityStatus
    lei: str | None = None
    # The source of the record that describes the entity: a registry or a list.
    source: NonEmptyStr
    # The other candidates this one is linked to. A registry's and a list's
    # record of one company are two entities joined by such a link.
    linked: list[CandidateLink] = []

    @field_validator("linked")
    @classmethod
    def _sort_linked(cls, value: list[CandidateLink]) -> list[CandidateLink]:
        return sorted(value, key=lambda link: link.entity_id)


class SanctionMatch(_Model):
    """The designations of one designated entity that reach one node."""

    entity_id: NonEmptyStr
    match_type: MatchType
    confidence: Confidence
    # True when at least one of the designations is active.
    is_active: bool
    # Equal to `entity_id` unless the designations crossed a link.
    designated_entity_id: NonEmptyStr
    # For each of jurisdiction, birth year and nationality: whether the node and
    # the designated entity both state it and agree (`AGREE`), both state it and
    # differ (`CONFLICT`), or not (`UNSTATED`). A name match with nothing else in
    # common is weaker, and one that conflicts is likely a homonym (Step 19).
    corroboration: dict[Corroborator, Corroboration]
    sanction_records: list[Sanction] = Field(min_length=1)

    @field_validator("sanction_records")
    @classmethod
    def _sort_records(cls, value: list[Sanction]) -> list[Sanction]:
        return sorted(value, key=lambda sanction: sanction.id)

    @field_validator("corroboration")
    @classmethod
    def _every_corroborator(
        cls, value: dict[Corroborator, Corroboration]
    ) -> dict[Corroborator, Corroboration]:
        if set(value) != set(CORROBORATORS):
            raise ValueError(f"corroboration must state each of {', '.join(CORROBORATORS)}")
        return {key: value[key] for key in CORROBORATORS}

    @property
    def jurisdictions_agree(self) -> bool:
        """Whether both records state the same jurisdiction (the test before Step 19,
        read by the test oracle `tests/oracles/engine_v3.py`)."""
        return self.corroboration["jurisdiction"] == "AGREE"

    def sort_key(self) -> tuple[str, str]:
        return (self.entity_id, self.designated_entity_id)


class OwnerEdge(_Model):
    """An owner, parent or controller of an entity, and the edge that says so."""

    owner: Entity
    relationship: Relationship


# --- Step 14: what an investigation reads beyond the screened graph -----------------------

AddressKind = Literal["LEGAL", "HEADQUARTERS", "OTHER"]


class AddressPeer(_Model):
    """Another entity at a place, and its record that says so."""

    entity: Entity
    kinds: list[AddressKind]
    address: NonEmptyStr
    provenance: Provenance


class SharedAddress(_Model):
    """A place an entity's records state, and the other entities at it.

    A place held by more than the query's mass limit (a formation agent's, a
    registered office) is `mass`: its count is given and its peers are not.
    """

    kinds: list[AddressKind]
    address: NonEmptyStr
    address_norm: NonEmptyStr
    country: str | None = None
    provenance: Provenance
    # Other entities at the place, all of them; `peers` holds at most the limit asked.
    total: int = Field(ge=0)
    mass: bool
    peers: list[AddressPeer]


class HeldEdge(_Model):
    """An entity held (owned, consolidated or controlled), and the edge that says so."""

    entity: Entity
    relationship: Relationship


class CommonController(_Model):
    """One owner, parent or controller of two or more of the entities asked about."""

    controller: Entity
    # The given entities it holds directly, and its edges to them.
    held_ids: list[NonEmptyStr]
    edges: list[Relationship]
    # A `CONTROLS` edge of basis `other` is a fund manager's (GLEIF): it may manage
    # thousands of funds, so sharing one says little.
    fund_manager: bool


class SiblingGroup(_Model):
    """A direct owner, parent or controller of an entity, and the other entities it holds."""

    parent: Entity
    relationship: Relationship
    # Every other entity it holds directly; `siblings` holds at most the limit asked.
    total: int = Field(ge=0)
    siblings: list[HeldEdge]
    fund_manager: bool


class SubGraph(_Model):
    """The graph around one target: everything a screen reads.

    `depth_up` holds the target (0) and every owner, parent and controller
    within `max_depth_up` hops, with the hop at which each was first reached.
    `down_ids` are context only: what the target owns or controls.
    """

    target_id: NonEmptyStr
    snapshot_set_id: NonEmptyStr
    max_depth_up: int = Field(ge=0)
    max_depth_down: int = Field(ge=0)
    nodes: list[Entity]
    edges: list[Relationship] = []
    depth_up: dict[str, int]
    down_ids: list[str] = []
    # Nodes at `max_depth_up` with an owner or controller outside the subgraph.
    truncated_at: list[str] = []
    # True when the target owns or controls more than the subgraph shows.
    down_truncated: bool = False
    reporting_exceptions: list[ReportingException] = []
    set_gaps: list[SetGap] = []
    links: list[EntityLink] = []
    # The date the graph was read as of (Step 22): only edges in force on it.
    # None reads the set as it stands on its own `as_of`.
    as_of: date | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("nodes")
    @classmethod
    def _sort_nodes(cls, value: list[Entity]) -> list[Entity]:
        return sorted(value, key=lambda node: node.id)

    @field_validator("edges")
    @classmethod
    def _sort_edges(cls, value: list[Relationship]) -> list[Relationship]:
        return sorted(value, key=lambda edge: edge.id)

    @field_validator("depth_up")
    @classmethod
    def _sort_depths(cls, value: dict[str, int]) -> dict[str, int]:
        return dict(sorted(value.items()))

    @field_validator("down_ids", "truncated_at")
    @classmethod
    def _sort_unique(cls, value: list[str]) -> list[str]:
        return sorted(set(value))

    @field_validator("reporting_exceptions")
    @classmethod
    def _sort_exceptions(cls, value: list[ReportingException]) -> list[ReportingException]:
        return sorted(value, key=lambda record: (record.entity_id, record.provenance.sort_key()))

    @field_validator("set_gaps")
    @classmethod
    def _sort_gaps(cls, value: list[SetGap]) -> list[SetGap]:
        return sorted(value, key=lambda gap: (gap.code, gap.subject_id))

    @field_validator("links")
    @classmethod
    def _sort_links(cls, value: list[EntityLink]) -> list[EntityLink]:
        return sorted(value, key=lambda link: (link.node_id, link.linked_node_id))

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        ids = [node.id for node in self.nodes]
        known = set(ids)
        if len(ids) != len(known):
            raise ValueError("a subgraph holds each node once")
        if self.depth_up.get(self.target_id) != 0:
            raise ValueError("the target is the node at depth 0")
        placed = set(self.depth_up) | set(self.down_ids)
        if placed != known:
            raise ValueError(f"nodes and their placement differ: {sorted(placed ^ known)}")
        for edge in self.edges:
            if edge.subject_id not in known or edge.object_id not in known:
                raise ValueError(f"edge {edge.id} has an end outside the subgraph")
        if not set(self.truncated_at) <= set(self.depth_up):
            raise ValueError("a truncated node is one of the upward nodes")
        return self

    @property
    def upward_ids(self) -> list[str]:
        """The target and its owners, parents and controllers. The rules read only these."""
        return list(self.depth_up)

    def node(self, entity_id: str) -> Entity:
        for node in self.nodes:
            if node.id == entity_id:
                return node
        raise KeyError(entity_id)

    def to_networkx(self) -> nx.MultiDiGraph:
        """Nodes and edges as a graph. Every edge runs upper -> lower, keyed by its id.

        A RELATED_TO edge has no direction and is never walked, so it is left out.
        """
        graph = nx.MultiDiGraph()
        for node in self.nodes:
            graph.add_node(node.id, entity=node, depth_up=self.depth_up.get(node.id))
        for edge in self.edges:
            if edge.rel_type == "RELATED_TO":
                continue
            upper, lower = upper_lower(edge)
            graph.add_edge(upper, lower, key=edge.id, relationship=edge)
        return graph


def upper_lower(edge: Relationship) -> tuple[str, str]:
    """(owner, parent or controller; the other end). A child is consolidated by its parent."""
    if edge.rel_type == "CONSOLIDATED_BY":
        return edge.object_id, edge.subject_id
    return edge.subject_id, edge.object_id
