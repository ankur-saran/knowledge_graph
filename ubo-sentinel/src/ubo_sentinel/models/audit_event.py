from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ubo_sentinel.models.decision import UtcDatetime
from ubo_sentinel.models.ontology import Role
from ubo_sentinel.models.provenance import NonEmptyStr

# One event per state transition (the decision statuses), plus a screen that
# failed and so made no decision, plus the runs that are about no one decision
# (`RUN_EVENTS`), plus an LLM annotation of a recorded decision (`ANNOTATED`,
# Step 13: advisory, never a transition). Later steps that add other event kinds
# widen this alias here.
EventType = Literal[
    "RECOMMENDED",
    "APPROVED",
    "OVERRIDDEN",
    "ESCALATED",
    "SCREEN_FAILED",
    "MONITOR_RUN",
    "ANNOTATED",
    "INTAKE_ASSISTED",
    "INVESTIGATED",
    "EXTRACTED",
    "EXTRACTION_REVIEWED",
    "BATCH_RUN",
]

# Events that record a run, not a decision: their `decision_id` is `<kind>:<run id>`
# (`monitor:<run id>`), no decision is folded from them, and one run id is
# recorded once. `INTAKE_ASSISTED` records the search variants a model proposed
# for a query (Step 13.5). `INVESTIGATED` records one investigation of a
# recommended decision, named in `payload.decision_id` (Step 14).
# `EXTRACTED` records one reading of a document and the holdings proposed from it (Step 15).
# `BATCH_RUN` records one batch of screens and what each row came to (Step 24).
RUN_EVENTS = frozenset({"MONITOR_RUN", "INTAKE_ASSISTED", "INVESTIGATED", "EXTRACTED", "BATCH_RUN"})
RUN_PREFIX = {
    "MONITOR_RUN": "monitor:",
    "INTAKE_ASSISTED": "intake:",
    "INVESTIGATED": "investigation:",
    "EXTRACTED": "extraction:",
    "BATCH_RUN": "batch:",
}
# An annotation is recorded once: the ledger keeps its id under this prefix.
ANNOTATION_KEY = "annotation:"
# A proposed holding is reviewed by an `EXTRACTION_REVIEWED` event whose id is
# `proposal:<proposal id>`; the ledger keeps who extracted it under `EXTRACTOR_KEY`.
PROPOSAL_PREFIX = "proposal:"
EXTRACTOR_KEY = "extractor:"


class AuditEvent(BaseModel):
    """One line of the append-only, hash-chained audit log."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int = Field(ge=0)
    decision_id: NonEmptyStr
    event_type: EventType
    actor: NonEmptyStr
    role: Role
    note: str | None = None
    payload: dict[str, Any] = {}
    created_at: UtcDatetime
    prev_hash: NonEmptyStr
    hash: NonEmptyStr
