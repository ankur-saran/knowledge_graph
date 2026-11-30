from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ubo_sentinel.models.canonical import short_id
from ubo_sentinel.models.provenance import Confidence, NonEmptyStr, Provenance
from ubo_sentinel.models.relationship import in_force

MatchType = Literal["DIRECT", "LEI", "REGISTRATION", "SUCCESSOR_LEI", "FUZZY_NAME"]

# The fields that describe the designation itself. A snapshot diff compares only
# these; `match_type` and `match_confidence` describe the link to `entity_id`.
DESIGNATION_FIELDS = ("program", "list_date", "list_source", "is_active", "start_date", "end_date")


def sanction_id(source: str, source_record_id: str, entity_id: str) -> str:
    return short_id([source, source_record_id, entity_id])


class Sanction(BaseModel):
    """One row per (designation, entity it reaches)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: NonEmptyStr
    entity_id: NonEmptyStr
    # The entity the designation record belongs to. It differs from `entity_id`
    # on a row that reached its entity through a link.
    designated_entity_id: NonEmptyStr
    program: NonEmptyStr
    list_date: date | None = None
    list_source: NonEmptyStr
    # In force on the record's own `as_of`.
    is_active: bool
    match_type: MatchType
    match_confidence: Confidence
    provenance: Provenance
    # The period the designation is in force (Step 22): `[start_date, end_date)`,
    # null unknown or open; left out of the dump when null.
    start_date: date | None = Field(default=None, exclude_if=lambda value: value is None)
    end_date: date | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def has_period(self) -> bool:
        """True when the source states when the designation began or ended."""
        return self.start_date is not None or self.end_date is not None

    def in_force_on(self, on: date) -> bool:
        return in_force(on, self.start_date, self.end_date, self.is_active, self.provenance.as_of)
