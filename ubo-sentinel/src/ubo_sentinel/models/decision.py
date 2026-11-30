from datetime import UTC, date
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from ubo_sentinel.models.canonical import short_id
from ubo_sentinel.models.evidence import DataGap, EffectiveExposure, EvidencePath, ReasonCode
from ubo_sentinel.models.provenance import NonEmptyStr

Recommendation = Literal["CLEAR", "REVIEW", "ESCALATE"]
DecisionStatus = Literal["RECOMMENDED", "APPROVED", "OVERRIDDEN", "ESCALATED"]
# What a review ends in. REVIEW is a recommendation, never an outcome.
FinalOutcome = Literal["CLEAR", "ESCALATE"]

UtcDatetime = Annotated[AwareDatetime, AfterValidator(lambda value: value.astimezone(UTC))]

REVIEWER_FIELDS = frozenset({"reviewed_by", "review_reason", "reviewed_at", "final_outcome"})
# `query` and `query_identifiers` are what the caller typed: two spellings of
# one name reach one decision.
NON_CANONICAL_FIELDS = REVIEWER_FIELDS | {
    "created_at",
    "status",
    "llm_annotations",
    "query",
    "query_identifiers",
}


def normalise_query(query: str) -> str:
    return " ".join(query.split()).casefold()


def not_found_subject(query: str, identifiers: dict[str, str] | None = None) -> str:
    """What a screen that found nothing was asked for: the query and any identifier given.

    Without the identifiers, two unknown LEIs screened with no name would be
    one subject, and so one decision.
    """
    pairs = [f"{name}={value}" for name, value in sorted((identifiers or {}).items())]
    return normalise_query(" ".join([query, *pairs]))


def compute_decision_id(
    target_id: str | None,
    query: str,
    snapshot_ids: dict[str, str],
    rule_pack_hash: str,
    engine_version: str,
    max_depth: int,
    graph_digest: str,
    pipeline_version: int,
    query_identifiers: dict[str, str] | None = None,
    as_of: date | None = None,
    engine_config_hash: str | None = None,
) -> str:
    """Deterministic id over the resolved snapshot ids, never the set alias.

    When no target was resolved, what was asked for takes its place. The
    graph digest and the pipeline version are part of it, so a change to the
    transform or to the agents gives a new id even when the package version
    has not moved. So is the engine configuration's hash (Step 23); a decision
    recorded before it existed has none, and its id is recomputed without it.
    """
    subject = target_id if target_id is not None else not_found_subject(query, query_identifiers)
    parts: list[object] = [
        subject,
        snapshot_ids,
        rule_pack_hash,
        engine_version,
        max_depth,
        graph_digest,
        pipeline_version,
    ]
    # A screen as of a date (Step 22) is another decision than the screen of the
    # set as it stands; the date is added only when given.
    if as_of is not None:
        parts.append(as_of.isoformat())
    if engine_config_hash is not None:
        parts.append({"engine_config_hash": engine_config_hash})
    return short_id(parts)


class Decision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    decision_id: NonEmptyStr
    query: str
    # The identifiers given with the query (`lei`, `registration_number`), as typed.
    query_identifiers: dict[str, str] = {}
    target_id: NonEmptyStr | None
    recommendation: Recommendation
    status: DecisionStatus
    reasons: list[ReasonCode] = []
    blocked_set: list[str] = []
    possibly_blocked_set: list[str] = []
    paths: list[EvidencePath] = []
    effective_exposure: EffectiveExposure = EffectiveExposure()
    data_gaps: list[DataGap] = []
    guardrail_warnings: list[str] = []
    memo_json: dict[str, Any] = {}
    llm_annotations: dict[str, Any] = {}
    # The resolved set id, never an alias: what the caller typed is in the audit event.
    snapshot_set_id: NonEmptyStr
    # Dataset -> resolved snapshot id.
    snapshot_ids: dict[str, str]
    rule_pack_id: NonEmptyStr
    rule_pack_hash: NonEmptyStr
    engine_version: NonEmptyStr
    # `PIPELINE_VERSION` of the agents that made the decision.
    pipeline_version: int = Field(ge=1)
    # The `gold_digest` of the graph the screen read.
    graph_digest: NonEmptyStr
    max_depth: int = Field(ge=0)
    # The date the screen read the graph as of (Step 22). In the canonical
    # payload; left out of the dump when None.
    as_of: date | None = Field(default=None, exclude_if=lambda value: value is None)
    # The hash of the engine configuration the screen ran under (`config/engine.yaml`,
    # Step 23). In the canonical payload and the id; None only on a decision recorded
    # before it existed, and then left out of the dump.
    engine_config_hash: NonEmptyStr | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    created_at: UtcDatetime
    # Empty on a RECOMMENDED decision; filled when the view is rebuilt from the audit log.
    reviewed_by: str | None = None
    review_reason: str | None = None
    reviewed_at: UtcDatetime | None = None
    # What the review ended in. A reviewed decision always has one.
    final_outcome: FinalOutcome | None = None

    @field_validator("reasons", "blocked_set", "possibly_blocked_set", "guardrail_warnings")
    @classmethod
    def _sort_unique[T: str](cls, value: list[T]) -> list[T]:
        return sorted(set(value))

    @field_validator("paths")
    @classmethod
    def _sort_paths(cls, value: list[EvidencePath]) -> list[EvidencePath]:
        return sorted(value, key=EvidencePath.sort_key)

    @field_validator("data_gaps")
    @classmethod
    def _sort_gaps(cls, value: list[DataGap]) -> list[DataGap]:
        return sorted(value, key=DataGap.sort_key)

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        expected = compute_decision_id(
            self.target_id,
            self.query,
            self.snapshot_ids,
            self.rule_pack_hash,
            self.engine_version,
            self.max_depth,
            self.graph_digest,
            self.pipeline_version,
            self.query_identifiers,
            self.as_of,
            self.engine_config_hash,
        )
        if self.decision_id != expected:
            raise ValueError(f"decision_id does not match its inputs (expected {expected})")

        overlap = set(self.blocked_set) & set(self.possibly_blocked_set)
        if overlap:
            raise ValueError(f"blocked and possibly-blocked sets overlap: {sorted(overlap)}")

        if self.status == "RECOMMENDED":
            if self.reviewed_by or self.review_reason or self.reviewed_at or self.final_outcome:
                raise ValueError("a RECOMMENDED decision has no reviewer fields")
        else:
            if not self.reviewed_by or self.reviewed_at is None:
                raise ValueError(f"a {self.status} decision needs reviewed_by and reviewed_at")
            if self.final_outcome is None:
                raise ValueError(f"a {self.status} decision needs a final_outcome")
            if self.status == "OVERRIDDEN" and not (self.review_reason or "").strip():
                raise ValueError("an OVERRIDDEN decision needs a review_reason")
        return self

    def canonical_payload(self) -> dict[str, Any]:
        """What determinism and replay compare: no times, status, LLM text, reviewer or query."""
        return self.model_dump(mode="json", exclude=set(NON_CANONICAL_FIELDS))
