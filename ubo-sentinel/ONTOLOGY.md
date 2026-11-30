# Ontology

The machine-readable source is [ontology/ontology.yaml](ontology/ontology.yaml). It is validated by `load_ontology()` in [src/ubo_sentinel/models/ontology.py](src/ubo_sentinel/models/ontology.py), and a test checks that it agrees with the Pydantic models in [src/ubo_sentinel/models/](src/ubo_sentinel/models/). This page describes the same content for people.

## Nodes

| Label | Meaning |
|---|---|
| `LegalEntity` | A company, holding, fund or other legal person |
| `Person` | A natural person (an owner, controller or designated individual) |
| `Vessel` | A ship (Step 21): an asset, owned or controlled, never an owner or a controller |
| `Aircraft` | An aircraft (Step 21): an asset, as a vessel is |

`Vessel` and `Aircraft` are the `asset_labels`: no edge type may name one as its subject, and Silver rejects a record whose owner, controller or parent is one (`ASSET_AS_OWNER`). A vessel's IMO number is its `registration_number` under the authority `IMO` (seven digits, without the `IMO` prefix); an aircraft's registration mark is one under `AIRCRAFT_<country>`. Records of one asset merge on that pair, as records of a company do on their registry's. An asset is not masked.

Every label has the same properties: `id`, `lei`, `registration_authority_id`, `registration_number`, `legal_name`, `aliases`, `jurisdiction`, `status`, `lei_status`, `entity_type`, `birth_dates`, `nationalities`, `repex_reason`.

- `id` is `lei:<LEI>` when the entity has an LEI, otherwise `<source>:<source_record_id>`.
- `status` is the entity's legal status: `ACTIVE`, `INACTIVE` or `UNKNOWN`, kept as the source published it.
- `lei_status` is the status of the entity's LEI record (GLEIF's registration status), empty for an entity without an LEI: `ISSUED`, `LAPSED`, `RETIRED`, `MERGED`, `DUPLICATE`, `ANNULLED`, `CANCELLED`, `TRANSFERRED`, `PENDING_TRANSFER`, `PENDING_ARCHIVAL` or `PENDING_VALIDATION`. The two are separate because an active entity may have a lapsed LEI. An LEI that is `LAPSED`, `RETIRED`, `MERGED`, `DUPLICATE` or `ANNULLED` is no longer kept up to date and is a data gap (`LAPSED_LEI`).
- `jurisdiction` is the ISO 3166-1 alpha-2 country, upper case (`US`, not `US-DE`); a value that is not a country code is read as no jurisdiction (`pipeline/jurisdiction.py`).
- `birth_dates` are ISO dates, possibly partial (`1970`, `1970-03`); `nationalities` are ISO 3166-1 alpha-2 countries. Both are empty when no record states them, which is always so for a `LegalEntity`. They corroborate or contradict a name match (`SanctionMatch.corroboration`).
- `repex_reason` summarises why a parent is not reported: the distinct `CATEGORY:reason` values, sorted and joined with `; `. The full reporting exceptions are separate records, each with a category (`DIRECT_PARENT` or `ULTIMATE_PARENT`), a reason and its own provenance.

### One entity from several records

- Records that share an LEI are one entity. So are records that share a registration authority and number, unless that would put two LEIs or two entity types in one entity; those two entities are linked instead.
- The entity is described by one of its records: a registry's before a list's, then the newest. A field that record leaves empty comes from the next record. `aliases` holds every other name and alias of every record; `birth_dates` and `nationalities` hold what any record states (Step 19).
- `supporting_records` lists every record of the entity, including the one that describes it.
- Entities with similar names are never merged. A pair that scores at least 0.85 is a link with that score as its confidence, unless both have an LEI or their jurisdictions differ.

## Edges

Every edge runs subject → object.

| Edge type | Subject → object | Subject may be | Object may be |
|---|---|---|---|
| `OWNS` | owner → asset | `LegalEntity`, `Person` | `LegalEntity`, `Vessel`, `Aircraft` |
| `CONSOLIDATED_BY` | child → parent | `LegalEntity` | `LegalEntity` |
| `CONTROLS` | controller → controlled | `LegalEntity`, `Person` | `LegalEntity`, `Vessel`, `Aircraft` |

Properties: `id`, `subject_id`, `object_id`, `rel_type`, `pct`, `basis`, `is_ultimate`, `valid_from`, `valid_to`.

- `pct` is a decimal percentage, greater than 0 and at most 100, kept to 4 decimal places. It is empty when the source gives no percentage; an empty `pct` is a data gap, never zero. A share a list writes as text is read on the cautious side, since it is compared with a threshold from below: `50`, `50%`, `50.0` and `12,5` as written, a range (`25-50`) at its upper bound, `<10` or `>50` at the bound it states; anything else (`majority`) is empty, and Silver counts it (`counts.unreadable.pct`).
- `basis` is one of `shareholding`, `as_trustee`, `as_firm_member`, `accounting_consolidation`, `directorship`, `board_appointment`, `significant_influence`, `other`, `family`, `associate`. An `OWNS` edge is `shareholding`, `as_trustee` or `as_firm_member` (Step 21: a stake held as a trustee or as a member of a firm, counted as the holder's own; one held as trustee is a `TRUST_HOLDING` gap, since whom it is held for is not known).
- `valid_from` and `valid_to` are the period the source states (Step 22): in force from `valid_from`, and no longer on `valid_to`; empty is unknown or open. An edge no longer in force on its record's `as_of` (an ended GLEIF relationship, a ceased PSC, a fixture row whose `valid_to` has passed) is kept, with an id that holds its period, in `graph_edges_ended`: only a screen as of a date reads it. On a date, an edge with no end stated is in force if its record is, and an ended one on any day before its record's `as_of`; a screen as of a date marks an edge whose source states no period as `HISTORY_UNKNOWN`.
- There is one edge per subject, object, relation and `is_ultimate` in force. When several records report it, the newest record that gives a percentage decides it, and `supporting_records` lists them all.
- Gold stores each edge's `upper_id` (owner, parent or controller) and `lower_id`. Only `pipeline/gold.py` and code under `graph/` reason about raw edge direction. Everything else asks for "owners or controllers of X".

## Designations

A sanctions designation is not an edge. Designations are rows in the `graph_sanctions` table, keyed by node id, with properties `id`, `entity_id`, `designated_entity_id`, `program`, `list_date`, `list_source`, `is_active`, `start_date`, `end_date`, `match_type`, `match_confidence`. `is_active` is whether it is in force on its record's `as_of`; `start_date` and `end_date` are its period (Step 22), read the way an edge's is by a screen as of a date.

There is one row per designation and entity it reaches. `program`, `list_date`, `list_source` and `is_active` describe the designation. `match_type` (`DIRECT`, `LEI`, `REGISTRATION`, `SUCCESSOR_LEI`, `FUZZY_NAME`) and `match_confidence` describe how the designation was linked to that entity:

| `match_type` | The designated record | `match_confidence` |
|---|---|---|
| `DIRECT` | is the record that describes the entity | 1 |
| `LEI` | joined the entity by a shared LEI | 1 |
| `REGISTRATION` | joined the entity by registration authority and number, or shares them with an entity it could not be merged into | 1 |
| `SUCCESSOR_LEI` | belongs to a record whose LEI GLEIF replaced (`DUPLICATE`, `MERGED`) by this entity's LEI, or to an entity of another type that names it as successor | 1 |
| `FUZZY_NAME` | belongs to another entity, linked to this one by name | the link's confidence |

A designation crosses one link and no further.

`designated_entity_id` is the entity the designation record belongs to. It equals `entity_id` on that entity's own row and differs on a row that crossed a link, so a row always says whose designation it is.

## Provenance

Every node, edge and designation carries: `source`, `source_record_id`, `snapshot_id`, `as_of` (a date) and `confidence` (0 to 1).

## Roles

| Role | Masked fields | Read-only | Decision rights |
|---|---|---|---|
| `analyst` | `Person`: `legal_name`, `aliases`, `registration_number`, `lei`, `birth_dates`, `nationalities` | no | none |
| `reviewer` | none | no | `APPROVED`, `OVERRIDDEN`, `ESCALATED` |
| `auditor` | none | yes | none |
| `engineer` | none | no | none |

A person can hold an LEI: GLEIF registers sole proprietors, whose legal name is a person's name. Their LEI is masked with the name, since GLEIF's public record names the person.

Each role also has a list of CLI commands it may run. Each build step adds the command it registers; so far `analyst` may run `screen`; `reviewer` may run `screen`, `review`, `audit-verify` and `audit-replay`; `engineer` may run `download`, `ingest`, `refresh`, `sample`, `normalize`, `build-graph`, `eval`, `bench` and `audit-verify`; and `auditor` may run `eval`, `bench`, `audit-verify` and `audit-replay`. Every role may run `ui`, the review UI: the role is chosen in it, and each of its panels checks the command it stands for (`screen`, `review`, `audit-verify`, `audit-replay`). Only `reviewer` may hold decision rights, and the loader rejects a file that gives them to any other role. The audit log reads those rights: a review event is refused from a role that does not hold the right to the status it sets.

## What the loader rejects

A missing or extra role, node label or edge type; `asset_labels` other than `Vessel` and `Aircraft`, or an edge type whose subject may be one; an unknown key at any level; an edge type without both ends or without endpoint labels; a provenance field list that differs from the five above; a masked field that is not a property of its label; decision rights on a role other than `reviewer`.
