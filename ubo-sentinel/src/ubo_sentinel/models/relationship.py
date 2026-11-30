from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from ubo_sentinel.models.canonical import quantize, short_id
from ubo_sentinel.models.provenance import NonEmptyStr, Provenance, sort_provenance

# Direction: OWNS is owner -> asset, CONSOLIDATED_BY is child -> parent,
# CONTROLS is controller -> controlled. RELATED_TO (Step 20) has no direction:
# its ends are stored in id order (`subject_id` < `object_id`). It is never
# ownership, never a hop, and no traversal walks it.
RelType = Literal["OWNS", "CONSOLIDATED_BY", "CONTROLS", "RELATED_TO"]
# The relations a traversal walks: every one but RELATED_TO.
GRAPH_RELATIONS: frozenset[str] = frozenset({"OWNS", "CONSOLIDATED_BY", "CONTROLS"})
RELATED = "RELATED_TO"
# `board_appointment` and `significant_influence` are Companies House natures of
# control (Step 17): the right to appoint the board, and significant influence.
# `family` and `associate` are the bases of a RELATED_TO edge (OpenSanctions
# `Family` and `Associate`, Step 20).
# `as_trustee` and `as_firm_member` (Step 21) are stakes a holder states as a
# trustee or as a member of a firm (the PSC `-as-trust` and `-as-firm` natures):
# counted as the holder's own; one held as trustee is a `TRUST_HOLDING` gap.
Basis = Literal[
    "shareholding",
    "as_trustee",
    "as_firm_member",
    "accounting_consolidation",
    "directorship",
    "board_appointment",
    "significant_influence",
    "other",
    "family",
    "associate",
]
# The bases of a CONTROLS edge, which a pack's `control_blocks` may list.
ControlBasis = Literal["directorship", "board_appointment", "significant_influence", "other"]
# The bases of a RELATED_TO edge.
RelatedBasis = Literal["family", "associate"]
# The bases of an OWNS edge.
OWNS_BASES: frozenset[str] = frozenset({"shareholding", "as_trustee", "as_firm_member"})
TRUSTEE_BASIS = "as_trustee"
# What a stake is a stake of (Step 16): shares, or votes.
Interest = Literal["equity", "voting"]
# Which ends of a stated range belong to it: "(]" is "more than low, at most high".
PctBounds = Literal["[]", "(]", "[)", "()"]
PCT_BOUNDS: tuple[PctBounds, ...] = ("[]", "(]", "[)", "()")

# Ownership percentage: Decimal, never float, so sums do not depend on input order.
Pct = Annotated[Decimal, AfterValidator(quantize), Field(gt=0, le=100)]
# The low end of a range may be 0 ("less than 10 %" is `(0, 10)`).
PctLow = Annotated[Decimal, AfterValidator(quantize), Field(ge=0, le=100)]


def relationship_id(
    subject_id: str,
    object_id: str,
    rel_type: str,
    is_ultimate: bool,
    interest: str | None = "equity",
) -> str:
    """An edge's id. A voting stake is another edge than the equity stake of the same pair;
    an equity edge keeps the id it had before stakes had an interest."""
    if interest in (None, "equity"):
        return short_id([subject_id, object_id, rel_type, is_ultimate])
    return short_id([subject_id, object_id, rel_type, is_ultimate, interest])


def ended_relationship_id(
    subject_id: str,
    object_id: str,
    rel_type: str,
    is_ultimate: bool,
    interest: str | None,
    valid_from: str | None,
    valid_to: str | None,
) -> str:
    """The id of an edge no longer in force on its record's `as_of` (Step 22).

    Its period is part of it, so a stake held, sold and bought again is two
    ended edges, and neither is the edge in force (which keeps `relationship_id`).
    Dates are ISO text, or None.
    """
    current = relationship_id(subject_id, object_id, rel_type, is_ultimate, interest)
    return short_id([current, "ended", valid_from, valid_to])


def in_force(
    on: date,
    start: date | None,
    end: date | None,
    current: bool,
    record_as_of: date,
) -> bool:
    """Whether an edge or a designation was in force on a date (Step 22).

    A period is `[start, end)`: in force from its start, and no longer on its
    end date (a PSC's `ceased_on`, OpenSanctions' `endDate`). A null start is
    unknown or open, so in force. A null end is open for a record in force on
    its own `as_of`; for one that is not (ended, on a date the source does not
    state), it is in force on any day before that `as_of`, the cautious side.
    """
    if start is not None and on < start:
        return False
    if end is not None:
        return on < end
    return current or on < record_as_of


class Relationship(BaseModel):
    """An edge, and the stake it states.

    `pct` is an exact stake. A stated range has `pct` null and its ends in
    `pct_low`, `pct_high` and `pct_bounds`; a point has all four, equal and
    closed (`[]`); a stake of unknown size has none. Given only `pct`, the
    other three are filled in; given a closed range of width 0, `pct` is.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: NonEmptyStr
    subject_id: NonEmptyStr
    object_id: NonEmptyStr
    rel_type: RelType
    pct: Pct | None = None
    pct_low: PctLow | None = None
    pct_high: Pct | None = None
    pct_bounds: PctBounds | None = None
    interest: Interest = "equity"
    basis: Basis
    is_ultimate: bool = False
    # The period the edge is in force (Step 22): `[valid_from, valid_to)`, null
    # unknown or open. Left out of the dump when null, so an edge without one is
    # written as it was before.
    valid_from: date | None = Field(default=None, exclude_if=lambda value: value is None)
    valid_to: date | None = Field(default=None, exclude_if=lambda value: value is None)
    provenance: Provenance
    supporting_records: list[Provenance] = []

    @property
    def has_period(self) -> bool:
        """True when the source states when the edge began or ended."""
        return self.valid_from is not None or self.valid_to is not None

    @model_validator(mode="before")
    @classmethod
    def _fill_point(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        pct = data.get("pct")
        low, high, bounds = data.get("pct_low"), data.get("pct_high"), data.get("pct_bounds")
        if pct is not None and low is None and high is None and bounds is None:
            return {**data, "pct_low": pct, "pct_high": pct, "pct_bounds": "[]"}
        if (
            pct is None
            and low is not None
            and high is not None
            and bounds == "[]"
            and Decimal(str(low)) == Decimal(str(high))
        ):
            return {**data, "pct": high}
        return data

    @model_validator(mode="after")
    def _check_stake(self) -> Self:
        ends = (self.pct_low, self.pct_high, self.pct_bounds)
        if any(end is None for end in ends) != all(end is None for end in ends):
            raise ValueError("a range states its low end, its high end and its bounds together")
        if self.pct_low is None:
            if self.pct is not None:
                raise ValueError("an exact stake is also its range")
            return self
        if self.pct_low > self.pct_high:
            raise ValueError("pct_low may not be above pct_high")
        if self.pct_low == self.pct_high:
            if self.pct_bounds != "[]":
                raise ValueError("a range of one value is closed: '[]'")
            if self.pct != self.pct_high:
                raise ValueError("a range of one value is the exact stake `pct`")
        elif self.pct is not None:
            raise ValueError("an exact stake is a range of one value")
        return self

    @model_validator(mode="after")
    def _check_period(self) -> Self:
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValueError("valid_to may not be before valid_from")
        return self

    @property
    def stated(self) -> bool:
        """True when the edge states a stake: a point or a range."""
        return self.pct_high is not None

    @property
    def is_range(self) -> bool:
        return self.pct_high is not None and self.pct is None

    @field_validator("supporting_records")
    @classmethod
    def _sort_supporting_records(cls, value: list[Provenance]) -> list[Provenance]:
        return sort_provenance(value)
