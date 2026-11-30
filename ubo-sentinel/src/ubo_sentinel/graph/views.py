"""Role-scoped views: what each role may see of the graph.

A `GraphView` wraps a store and offers the query API with the role's rules
applied. The screening pipeline reads the store itself, unmasked, so that a
decision does not depend on who asked; everything shown to a person, exported
or sent to a model goes through a view.
"""

import copy
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import duckdb

from ubo_sentinel.audit.log import AuditLog
from ubo_sentinel.graph import queries
from ubo_sentinel.graph.store import GraphStore, id_list
from ubo_sentinel.models.canonical import sha256_hex, short_id
from ubo_sentinel.models.change import Change, EntityHistoryStep
from ubo_sentinel.models.decision import Decision
from ubo_sentinel.models.entity import Entity
from ubo_sentinel.models.evidence import EvidencePath
from ubo_sentinel.models.graph import (
    AddressPeer,
    AffectedEntity,
    CommonController,
    EntityLink,
    EntityMatch,
    HeldEdge,
    OwnerEdge,
    RepexRecord,
    SanctionMatch,
    SharedAddress,
    SiblingGroup,
    SubGraph,
)
from ubo_sentinel.models.memo import DecisionView, Memo
from ubo_sentinel.models.ontology import OntologyConfig, require_write
from ubo_sentinel.models.provenance import Provenance
from ubo_sentinel.models.relationship import Relationship
from ubo_sentinel.models.sanction import Sanction

MASK = "[PII MASKED]"
# Masked fields whose values are replaced where they are written but never
# searched for in text: a year of birth or a country code names no one, and
# appears everywhere ("GB" is every UK company's jurisdiction) (Step 19).
UNSEARCHED_FIELDS = frozenset({"birth_dates", "nationalities"})

# Roles that see what was built and nothing of the graph itself. The ontology
# has no property for this, so it is the one rule here that names a role.
METADATA_ONLY_ROLES = frozenset({"engineer"})

_PROVENANCE_KEY = ("source", "source_record_id", "snapshot_id")

# Fields of a change (`models/change.py`) whose values are node ids.
_CHANGE_ID_FIELDS = frozenset(
    {"node_id", "designated_node_id", "upper_id", "lower_id", "linked_node_id", "entity_id",
     "subject_id"}
)  # fmt: skip


def _node_ids(change: Change) -> list[str]:
    """Every node id a change holds: its anchors and its id fields before and after."""
    rows = [row for row in (change.before, change.after) if row]
    held = [row[name] for row in rows for name in _CHANGE_ID_FIELDS & row.keys() if row[name]]
    return [*change.anchor_ids, *held]


def pseudonym_for(entity_id: str, label: str) -> str:
    """A stable stand-in for a masked node's id.

    An unsalted hash: it keeps a person's name off the screen, it is not
    anonymisation.
    """
    return f"{label.lower()}:{short_id([entity_id])}"


def _masked_fields(role: str, ontology: OntologyConfig) -> dict[str, set[str]]:
    """Label -> the properties the role does not see."""
    if role not in ontology.roles:
        raise PermissionError(f"Unknown role '{role}'.")
    return {label: set(fields) for label, fields in ontology.roles[role].masked_fields.items()}


def mask_candidates(
    candidates: list[EntityMatch], role: str, ontology: OntologyConfig
) -> list[EntityMatch]:
    """Resolver candidates as the role sees them, in the same order."""
    hidden = _masked_fields(role, ontology)
    if not hidden:
        return candidates
    ids = {
        match.entity_id: pseudonym_for(match.entity_id, match.entity_type)
        for match in candidates
        if match.entity_type in hidden
    }
    masked = []
    for match in candidates:
        update: dict[str, Any] = {
            "linked": [
                link.model_copy(update={"entity_id": ids.get(link.entity_id, link.entity_id)})
                for link in match.linked
            ]
        }
        if match.entity_id in ids:
            update |= {"entity_id": ids[match.entity_id], **_masked_candidate_fields(match, hidden)}
        masked.append(match.model_copy(update=update))
    return masked


def _masked_candidate_fields(match: EntityMatch, hidden: dict[str, set[str]]) -> dict[str, str]:
    """A masked candidate's names, and any other masked property it carries (its LEI)."""
    fields = {"legal_name", "matched_name"} | (
        hidden[match.entity_type] & set(EntityMatch.model_fields)
    )
    return {name: MASK for name in sorted(fields) if getattr(match, name) is not None}


def masked_values(decision: Decision, role: str, ontology: OntologyConfig) -> list[str]:
    """Every value of the decision that the role must not be shown.

    The ids, the masked properties and the record ids of the entities the role
    sees masked, and the record ids of their designations.
    """
    hidden = _masked_fields(role, ontology)
    memo = Memo.model_validate(decision.memo_json)
    values: set[str] = set()
    masked_ids = set()
    for entity in memo.entities:
        if entity.entity_type not in hidden:
            continue
        masked_ids.add(entity.id)
        values.update((entity.id, entity.provenance.source_record_id))
        for name in hidden[entity.entity_type] - UNSEARCHED_FIELDS:
            value = getattr(entity, name, None)
            values.update(value if isinstance(value, list) else [value] if value else [])
    for match in memo.matches:
        if match.designated_entity_id in masked_ids:
            values.update(c.provenance.source_record_id for c in match.citations if c.provenance)
    return sorted(values)


def mask_decision(decision: Decision, role: str, ontology: OntologyConfig) -> DecisionView:
    """A decision as the role sees it.

    What is masked is read from the memo's own entity table, so a decision made
    on another snapshot set is masked as well as one made on the open set.
    """
    hidden = _masked_fields(role, ontology)
    memo = Memo.model_validate(decision.memo_json)
    data = decision.model_dump(mode="json", exclude={"memo_json"})
    data |= {
        "memo": copy.deepcopy(decision.memo_json),
        "payload_sha256": sha256_hex(decision.canonical_payload()),
        "viewer_role": role,
    }
    masked = [entity for entity in memo.entities if entity.entity_type in hidden]
    if not masked:
        return DecisionView.model_validate(data)

    ids = {entity.id: pseudonym_for(entity.id, entity.entity_type) for entity in masked}
    # The records that are a masked party's identity: its own, and its designations.
    records = {_record_key(entity.provenance.model_dump(mode="json")) for entity in masked}
    for match in memo.matches:
        if match.designated_entity_id in ids:
            records.update(
                _record_key(c.provenance.model_dump(mode="json"))
                for c in match.citations
                if c.provenance
            )
    for row in data["memo"]["entities"]:
        if row["id"] not in ids:
            continue
        for name in hidden[row["entity_type"]]:
            value = row.get(name)
            if isinstance(value, list):
                row[name] = [MASK] if value else []
            elif value is not None:
                row[name] = MASK

    def replace(value: Any) -> Any:
        if isinstance(value, str):
            return ids.get(value, value)
        if isinstance(value, list):
            return [replace(item) for item in value]
        if isinstance(value, dict):
            if set(_PROVENANCE_KEY) <= set(value) and _record_key(value) in records:
                value = value | {"source_record_id": MASK}
            return {ids.get(key, key): replace(item) for key, item in value.items()}
        return value

    data = replace(data)
    if decision.target_id in ids:
        # The query that found a masked party is that party's name, and an
        # identifier given with it is that party's too.
        data["query"] = MASK
        data["query_identifiers"] = dict.fromkeys(data["query_identifiers"], MASK)
    # An annotation made from the analyst's view (Step 13, `llm/egress.py`) holds only
    # what that view holds, so it stays; any other is withheld from a masking role.
    kept = {
        feature: annotation
        for feature, annotation in data["llm_annotations"].items()
        if isinstance(annotation, dict) and annotation.get("egress") == "analyst_masked"
    }
    data |= {"llm_annotations": kept, "masked": True}
    return DecisionView.model_validate(data)


def _record_key(provenance: dict[str, Any]) -> tuple[str, ...]:
    return tuple(provenance[key] for key in _PROVENANCE_KEY)


class GraphView:
    def __init__(self, store: GraphStore, role: str, ontology: OntologyConfig) -> None:
        if role not in ontology.roles:
            raise PermissionError(f"Unknown role '{role}'.")
        self.store = store
        self.role = role
        self._ontology = ontology
        # Label -> the properties this role does not see.
        self._masked_fields = _masked_fields(role, ontology)
        # Node id -> label, for the ids met so far.
        self._labels: dict[str, str] = {}
        # Pseudonym -> node id, for the pseudonyms this view has handed out.
        self._real_ids: dict[str, str] = {}
        # Masked node id -> what the role may not see of it (`masked_values_met()`).
        self._met: dict[str, set[str]] = {}

    @classmethod
    @contextmanager
    def open(
        cls,
        role: str,
        snapshot: str,
        ontology: OntologyConfig,
        con: duckdb.DuckDBPyConnection | None = None,
    ) -> Iterator["GraphView"]:
        with GraphStore.open(snapshot, con) as store:
            yield cls(store, role, ontology)

    @classmethod
    def time_travel(
        cls,
        role: str,
        snapshot_set_id: str,
        ontology: OntologyConfig,
        con: duckdb.DuckDBPyConnection | None = None,
    ):
        """A view on one explicit set id: the graph as a past decision read it."""
        return cls.open(role, snapshot_set_id, ontology, con)

    # --- what the role may do -----------------------------------------------------------

    def require_write(self) -> None:
        """Raise unless the role may write (a decision, a review, an audit event)."""
        require_write(self._ontology, self.role)

    def build_info(self) -> dict[str, Any]:
        """What was built for the set. Every role may read it."""
        return self.store.build_info()

    def _require_graph(self) -> None:
        if self.role in METADATA_ONLY_ROLES:
            raise PermissionError(f"Role '{self.role}' sees pipeline metadata only.")

    # --- the query API ------------------------------------------------------------------

    def resolve_entity(
        self,
        query: str,
        lei: str | None = None,
        registration_number: str | None = None,
        jurisdiction: str | None = None,
        max_candidates: int = 10,
    ) -> list[EntityMatch]:
        self._require_graph()
        found = queries.resolve_entity(
            self.store, query, lei, registration_number, jurisdiction, max_candidates
        )
        self._labels.update({match.entity_id: match.entity_type for match in found})
        return [self._mask_match(match) for match in found]

    def get_ownership_subgraph(
        self, entity_id: str, max_depth_up: int, max_depth_down: int
    ) -> SubGraph:
        self._require_graph()
        subgraph = queries.get_ownership_subgraph(
            self.store, self._real(entity_id), max_depth_up, max_depth_down
        )
        return self.mask_subgraph(subgraph)

    def get_sanctioned_nodes(self, subgraph: SubGraph) -> list[SanctionMatch]:
        """`subgraph` is one this view returned; its ids may be pseudonyms."""
        self._require_graph()
        real = subgraph.model_copy(
            update={
                "nodes": [n.model_copy(update={"id": self._real(n.id)}) for n in subgraph.nodes]
            }
        )
        found = queries.get_sanctioned_nodes(self.store, real)
        self._learn([m.entity_id for m in found] + [m.designated_entity_id for m in found])
        return sorted((self._mask_sanction_match(m) for m in found), key=SanctionMatch.sort_key)

    def get_reporting_exceptions(self, entity_id: str) -> list[RepexRecord]:
        self._require_graph()
        found = queries.get_reporting_exceptions(self.store, self._real(entity_id))
        self._learn([record.entity_id for record in found])
        return [self._mask_exception(record) for record in found]

    def get_entity_by_id(self, entity_id: str) -> Entity | None:
        self._require_graph()
        found = queries.get_entity_by_id(self.store, self._real(entity_id))
        return self._mask_entity(found) if found else None

    def get_direct_owners(self, entity_id: str) -> list[OwnerEdge]:
        self._require_graph()
        entity_id = self._real(entity_id)
        found = queries.get_direct_owners(self.store, entity_id)
        self._learn([entity_id, *(item.owner.id for item in found)])
        return [
            OwnerEdge(
                owner=self._mask_entity(item.owner), relationship=self._mask_edge(item.relationship)
            )
            for item in found
        ]

    def get_affected_entities(self, changed_node_id: str, max_depth: int) -> list[str]:
        self._require_graph()
        found = queries.get_affected_entities(self.store, self._real(changed_node_id), max_depth)
        self._learn(found)
        return sorted(self._id(node_id) for node_id in found)

    def get_affected_by(self, node_ids: list[str], max_depth: int) -> list[AffectedEntity]:
        self._require_graph()
        found = queries.get_affected_by(self.store, [self._real(n) for n in node_ids], max_depth)
        self._learn([item.entity_id for item in found] + [item.origin_id for item in found])
        return [
            AffectedEntity(
                entity_id=self._id(item.entity_id),
                origin_id=self._id(item.origin_id),
                hops=item.hops,
            )
            for item in found
        ]

    def get_missing_source_records(self, provenances: list[Provenance]) -> list[Provenance]:
        """The citations that name no record. Ids only, which no role sees masked."""
        self._require_graph()
        return queries.get_missing_source_records(self.store, provenances)

    def get_source_record(self, provenance: Provenance) -> dict[str, Any] | None:
        """The published record, or a stub when it concerns an entity this role sees masked."""
        self._require_graph()
        record = queries.get_source_record(self.store, provenance)
        if record is None or not self._masked_fields:
            return record
        if self._concerns_masked(provenance):
            return {
                "masked": True,
                "source": provenance.source,
                "snapshot_id": provenance.snapshot_id,
                "as_of": provenance.as_of.isoformat(),
            }
        return record

    def get_decision_by_id(
        self, decision_id: str, log: AuditLog | None = None
    ) -> DecisionView | None:
        """A recorded decision as this role sees it, from the caller's log or `UBO_VAR`'s."""
        self._require_graph()
        found = queries.get_decision_by_id(self.store, decision_id, log)
        return self.mask_decision(found) if found else None

    # --- Step 14: beyond the screened graph -----------------------------------------------
    # An address of an entity this role sees masked is masked with it: for a person
    # it is where they live. The ontology masks a label's fields; an address is
    # read here as one of them.

    def get_entities_sharing_address(self, entity_id: str, limit: int = 50) -> list[SharedAddress]:
        self._require_graph()
        entity_id = self._real(entity_id)
        found = queries.get_entities_sharing_address(self.store, entity_id, limit)
        self._learn([entity_id, *(peer.entity.id for item in found for peer in item.peers)])
        masked = self._is_masked(entity_id)
        return [
            item.model_copy(
                update={
                    "peers": [self._mask_peer(peer) for peer in item.peers],
                    **(
                        {
                            "address": MASK,
                            "address_norm": MASK,
                            "provenance": self._mask_provenance(item.provenance),
                        }
                        if masked
                        else {}
                    ),
                }
            )
            for item in found
        ]

    def get_common_controllers(
        self, entity_ids: list[str], limit: int = 50
    ) -> list[CommonController]:
        self._require_graph()
        found = queries.get_common_controllers(
            self.store, [self._real(i) for i in entity_ids], limit
        )
        self._learn([i for item in found for i in (item.controller.id, *item.held_ids)])
        return [
            CommonController(
                controller=self._mask_entity(item.controller),
                held_ids=sorted(self._id(i) for i in item.held_ids),
                edges=[self._mask_edge(edge) for edge in item.edges],
                fund_manager=item.fund_manager,
            )
            for item in found
        ]

    def get_sibling_entities(self, entity_id: str, limit: int = 50) -> list[SiblingGroup]:
        self._require_graph()
        entity_id = self._real(entity_id)
        found = queries.get_sibling_entities(self.store, entity_id, limit)
        self._learn([entity_id])
        return [
            SiblingGroup(
                parent=self._mask_entity(item.parent),
                relationship=self._mask_edge(item.relationship),
                total=item.total,
                siblings=[
                    HeldEdge(
                        entity=self._mask_entity(held.entity),
                        relationship=self._mask_edge(held.relationship),
                    )
                    for held in item.siblings
                ],
                fund_manager=item.fund_manager,
            )
            for item in found
        ]

    def find_paths_between(
        self, source_id: str, target_id: str, max_depth: int, max_paths: int = 50
    ) -> list[EvidencePath]:
        self._require_graph()
        found = queries.find_paths_between(
            self.store, self._real(source_id), self._real(target_id), max_depth, max_paths
        )
        self._learn([node for path in found for node in path.node_ids])
        return [
            path.model_copy(update={"node_ids": [self._id(node) for node in path.node_ids]})
            for path in found
        ]

    def get_entity_history(self, entity_id: str, max_sets: int = 5) -> list[EntityHistoryStep]:
        self._require_graph()
        entity_id = self._real(entity_id)
        found = queries.get_entity_history(self.store, entity_id, max_sets)
        self._learn([entity_id, *(i for step in found for c in step.changes for i in _node_ids(c))])
        return [
            step.model_copy(update={"changes": [self._mask_change(c) for c in step.changes]})
            for step in found
        ]

    # --- masking ------------------------------------------------------------------------

    def pseudonym(self, entity_id: str, label: str) -> str:
        """The stand-in for a masked node's id; the view remembers whose it is."""
        alias = pseudonym_for(entity_id, label)
        self._real_ids[alias] = entity_id
        return alias

    def is_pseudonym(self, entity_id: str) -> bool:
        return entity_id in self._real_ids

    def masked_values_met(self) -> list[str]:
        """Every value this role may not see of the masked nodes this view has handed out:
        the id, the masked properties, the record ids. A check of what leaves the view,
        for a node that no decision's memo holds (`masked_values()` reads the memo)."""
        for entity_id in sorted(set(self._real_ids.values()) - set(self._met)):
            values = {entity_id}
            entity = queries.get_entity_by_id(self.store, entity_id)
            if entity is not None:
                records = [entity.provenance, *entity.supporting_records]
                values.update(record.source_record_id for record in records)
                for name in self._masked_fields.get(entity.entity_type, set()) - UNSEARCHED_FIELDS:
                    value = getattr(entity, name)
                    values.update(value if isinstance(value, list) else [value] if value else [])
            self._met[entity_id] = values
        return sorted(set().union(*self._met.values()))

    def mask_decision(self, decision: Decision) -> DecisionView:
        return mask_decision(decision, self.role, self._ontology)

    def mask_candidates(self, candidates: list[EntityMatch]) -> list[EntityMatch]:
        return mask_candidates(candidates, self.role, self._ontology)

    def mask_subgraph(self, subgraph: SubGraph) -> SubGraph:
        """The subgraph as this role sees it. Unchanged for a role that masks nothing."""
        self._labels.update({node.id: node.entity_type for node in subgraph.nodes})
        if not self._masked_fields:
            return subgraph
        self._learn([link.linked_node_id for link in subgraph.links])
        return SubGraph(
            target_id=self._id(subgraph.target_id),
            snapshot_set_id=subgraph.snapshot_set_id,
            max_depth_up=subgraph.max_depth_up,
            max_depth_down=subgraph.max_depth_down,
            nodes=[self._mask_entity(node) for node in subgraph.nodes],
            edges=[self._mask_edge(edge) for edge in subgraph.edges],
            depth_up={self._id(node_id): depth for node_id, depth in subgraph.depth_up.items()},
            down_ids=[self._id(node_id) for node_id in subgraph.down_ids],
            truncated_at=[self._id(node_id) for node_id in subgraph.truncated_at],
            down_truncated=subgraph.down_truncated,
            reporting_exceptions=[self._mask_exception(r) for r in subgraph.reporting_exceptions],
            set_gaps=[
                gap.model_copy(update={"subject_id": self._id(gap.subject_id)})
                for gap in subgraph.set_gaps
            ],
            links=[self._mask_link(link) for link in subgraph.links],
        )

    def _is_masked(self, entity_id: str) -> bool:
        return self._labels.get(entity_id) in self._masked_fields

    def _id(self, entity_id: str) -> str:
        if self._is_masked(entity_id):
            return self.pseudonym(entity_id, self._labels[entity_id])
        return entity_id

    def _real(self, entity_id: str) -> str:
        """The node id behind a pseudonym this view handed out; any other id as it is."""
        return self._real_ids.get(entity_id, entity_id)

    def _learn(self, ids: list[str]) -> None:
        """Look up the label of each id not met before. Only a masking role needs them."""
        unknown = sorted(set(ids) - set(self._labels))
        if not unknown or not self._masked_fields:
            return
        rows = self.store.con.execute(
            f"SELECT id, label FROM graph_nodes WHERE snapshot_set_id = ? AND id IN {id_list()}",
            [self.store.set_id, unknown],
        ).fetchall()
        self._labels.update(dict(rows))

    def _mask_provenance(self, provenance: Provenance) -> Provenance:
        # The record id of a masked node is its identity.
        return provenance.model_copy(update={"source_record_id": MASK})

    def _mask_entity(self, entity: Entity) -> Entity:
        self._labels[entity.id] = entity.entity_type
        hidden = self._masked_fields.get(entity.entity_type)
        if not hidden:
            return entity
        update: dict[str, Any] = {
            "id": self.pseudonym(entity.id, entity.entity_type),
            "provenance": self._mask_provenance(entity.provenance),
            "supporting_records": [self._mask_provenance(p) for p in entity.supporting_records],
        }
        for name in hidden:
            value = getattr(entity, name)
            if isinstance(value, list):
                update[name] = [MASK] if value else []
            elif value is not None:
                update[name] = MASK
        return entity.model_copy(update=update)

    def _mask_peer(self, peer: AddressPeer) -> AddressPeer:
        if not self._is_masked(peer.entity.id):
            return peer
        return AddressPeer(
            entity=self._mask_entity(peer.entity),
            kinds=peer.kinds,
            address=MASK,
            provenance=self._mask_provenance(peer.provenance),
        )

    def _mask_change(self, change: Change) -> Change:
        """A change with each node id it holds as this role knows the node."""

        def ids(row: dict[str, Any] | None) -> dict[str, Any] | None:
            if row is None:
                return None
            return {k: self._id(v) if k in _CHANGE_ID_FIELDS and v else v for k, v in row.items()}

        key = change.key
        if change.domain == "entity":
            key = self._id(key)
        elif change.domain in ("link", "set_gap"):
            head, _, tail = key.partition("|")
            key = (
                f"{self._id(head)}|{self._id(tail)}"
                if change.domain == "link"
                else (f"{head}|{self._id(tail)}")
            )
        elif change.domain == "exception" and any(
            self._is_masked(row["entity_id"]) for row in (change.before, change.after) if row
        ):
            # The key is the exception record's id, which names the party.
            key = f"{key.partition('|')[0]}|{MASK}"
        return change.model_copy(
            update={
                "key": key,
                "anchor_ids": sorted(self._id(i) for i in change.anchor_ids),
                "before": ids(change.before),
                "after": ids(change.after),
            }
        )

    def _mask_edge(self, edge: Relationship) -> Relationship:
        return edge.model_copy(
            update={"subject_id": self._id(edge.subject_id), "object_id": self._id(edge.object_id)}
        )

    def _mask_exception(self, record: RepexRecord) -> RepexRecord:
        return record.model_copy(update={"entity_id": self._id(record.entity_id)})

    def _mask_link(self, link: EntityLink) -> EntityLink:
        return link.model_copy(
            update={
                "node_id": self._id(link.node_id),
                "linked_node_id": self._id(link.linked_node_id),
                "linked_name": MASK if self._is_masked(link.linked_node_id) else link.linked_name,
            }
        )

    def _mask_match(self, match: EntityMatch) -> EntityMatch:
        if not self._masked_fields:
            return match
        # A candidate that is not masked may still be linked to one that is.
        update: dict[str, Any] = {
            "linked": [
                link.model_copy(update={"entity_id": self._id(link.entity_id)})
                for link in match.linked
            ]
        }
        if match.entity_type in self._masked_fields:
            update |= {
                "entity_id": self.pseudonym(match.entity_id, match.entity_type),
                **_masked_candidate_fields(match, self._masked_fields),
            }
        return match.model_copy(update=update)

    def _mask_sanction(self, sanction: Sanction) -> Sanction:
        update: dict[str, Any] = {
            "entity_id": self._id(sanction.entity_id),
            "designated_entity_id": self._id(sanction.designated_entity_id),
        }
        # The record of a masked party's designation names that party.
        if self._is_masked(sanction.designated_entity_id):
            update["provenance"] = self._mask_provenance(sanction.provenance)
        return sanction.model_copy(update=update)

    def _mask_sanction_match(self, match: SanctionMatch) -> SanctionMatch:
        return match.model_copy(
            update={
                "entity_id": self._id(match.entity_id),
                "designated_entity_id": self._id(match.designated_entity_id),
                "sanction_records": [self._mask_sanction(s) for s in match.sanction_records],
            }
        )

    def _concerns_masked(self, provenance: Provenance) -> bool:
        """True when the cited record describes, or points at, a node this role sees masked."""
        key = [self.store.set_id, provenance.source, provenance.source_record_id,
               provenance.snapshot_id]  # fmt: skip
        where = "snapshot_set_id = ? AND source = ? AND source_record_id = ? AND snapshot_id = ?"
        con = self.store.con
        ids = {
            entity_id
            for (entity_id,) in con.execute(
                f"SELECT entity_id FROM silver_entity_xref WHERE {where}", key
            ).fetchall()
        }
        ids.update(
            entity_id
            for (entity_id,) in con.execute(
                f"SELECT designated_node_id FROM graph_sanctions WHERE {where}", key
            ).fetchall()
        )
        ids.update(
            entity_id
            for (entity_id,) in con.execute(
                f"SELECT entity_id FROM silver_reporting_exceptions WHERE {where}", key
            ).fetchall()
        )
        # An address record (Step 14's context layer) names whose address it is.
        if con.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_name = 'ctx_addresses'"
        ).fetchone():
            ids.update(
                entity_id
                for (entity_id,) in con.execute(
                    f"SELECT entity_id FROM ctx_addresses WHERE {where}", key
                ).fetchall()
            )
        # An edge cites the record that decided it and every record that supports it.
        cited = json.dumps(provenance.source_record_id, ensure_ascii=False)
        for subject_id, object_id, supporting in con.execute(
            "SELECT subject_id, object_id, supporting_records FROM graph_edges"
            " WHERE snapshot_set_id = ? AND contains(CAST(supporting_records AS VARCHAR), ?)",
            [self.store.set_id, cited],
        ).fetchall():
            if any(
                (r["source"], r["source_record_id"], r["snapshot_id"]) == tuple(key[1:])
                for r in json.loads(supporting)
            ):
                ids.update((subject_id, object_id))
        self._learn(sorted(ids))
        return any(self._is_masked(entity_id) for entity_id in ids)
