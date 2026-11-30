"""Vocabulary shared by the gold scenarios, the rule engine and the memo."""

from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from ubo_sentinel.models.canonical import quantize
from ubo_sentinel.models.provenance import NonEmptyStr, Provenance

GapCode = Literal[
    "NULL_PCT_EDGE",
    "REPORTING_EXCEPTION",
    "LAPSED_LEI",
    "REVIEW_BAND_MATCH",
    "PCT_SUM_OVER_100",
    # The upward traversal stopped at max_depth with owners still unexplored.
    "DEPTH_LIMIT_REACHED",
    # A node is linked by name to another record that has owners or controllers
    # of its own; the screened graph does not show them.
    "POSSIBLE_DUPLICATE",
    # Records of one ownership edge state different stakes (Step 15: a document and a
    # registry or list); the newest decides the edge, and this says they disagree.
    "CONFLICTING_PCT",
    # An ownership edge states its stake as a range, not one figure (Step 16). It
    # decides where the range alone makes the node it leads into possibly blocked.
    "PCT_RANGE",
    # A designation on one of the pack's lists whose program the pack ignores
    # (`programs`, Step 20). It seeds nothing and never decides.
    "PROGRAM_NOT_APPLIED",
    # An ownership edge whose stake is held as a trustee (Step 21): counted as the
    # trustee's, and the beneficiaries are unknown. It decides on a path.
    "TRUST_HOLDING",
    # On a screen as of a date (Step 22): an edge, or a designation on a node,
    # whose source states no period, so it was read as in force that day. It
    # decides on a path.
    "HISTORY_UNKNOWN",
]

# Why a recommendation was made. The last four come from the agent pipeline, not the rules.
ReasonCode = Literal[
    "DIRECT_DESIGNATION",
    "DERIVED_50PCT",
    "POSSIBLY_BLOCKED",
    "EFFECTIVE_EXPOSURE",
    "NEAR_MISS_AGGREGATE",
    "DECISION_RELEVANT_GAP",
    "CONTROL_LINK",
    # A designation on a list the pack does not apply would block or possibly
    # block the target under the pack's own test.
    "OTHER_REGIME_DESIGNATION",
    "ENTITY_NOT_FOUND",
    # The graph above the target has more evidence paths than the rule pack allows.
    "EVIDENCE_LIMIT_EXCEEDED",
    "GUARDRAIL_FAILED",
    "PIPELINE_ERROR",
]

Exposure = Annotated[Decimal, AfterValidator(quantize), Field(ge=0)]


class EvidencePath(BaseModel):
    """A path from a blocked party to the target: n nodes joined by n-1 edges."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    node_ids: list[NonEmptyStr] = Field(min_length=1)
    edge_ids: list[NonEmptyStr]

    @model_validator(mode="after")
    def _check_shape(self) -> Self:
        if len(self.edge_ids) != len(self.node_ids) - 1:
            raise ValueError("a path needs exactly one fewer edge than nodes")
        return self

    def sort_key(self) -> tuple[list[str], list[str]]:
        return (self.node_ids, self.edge_ids)


class DataGap(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: GapCode
    # A node id or an edge id.
    subject_id: NonEmptyStr
    decision_relevant: bool
    provenance: Provenance

    def sort_key(self) -> tuple[str, str, tuple[str, str, str, str]]:
        return (self.code, self.subject_id, self.provenance.sort_key())


class EffectiveExposure(BaseModel):
    """Multiplicative exposure. A risk signal only, not the legal test."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_pct: Exposure | None = None
    sum_pct: Exposure | None = None
    # True when a path contains a null-% edge, so the figures are a lower bound.
    has_unknown: bool = False
    # With a counted path that holds a range (Step 16): the figures above are taken
    # over the ranges' low ends, these over their high ends. Left out of the dump
    # otherwise, so an exposure over points is written as it was before.
    max_pct_high: Exposure | None = Field(default=None, exclude_if=lambda value: value is None)
    sum_pct_high: Exposure | None = Field(default=None, exclude_if=lambda value: value is None)
