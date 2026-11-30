"""Schema for a rule pack (`rules/*.yaml`) and its loader.

Every threshold the rule engine reads is here; none is written in Python.
"""

import re
from decimal import Decimal
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ubo_sentinel.models.canonical import sha256_hex
from ubo_sentinel.models.graph import Corroborator
from ubo_sentinel.models.provenance import Confidence, NonEmptyStr
from ubo_sentinel.models.relationship import ControlBasis
from ubo_sentinel.pipeline.entity_linking import LINK_FLOOR

# Commands are run from the repository root.
RULES_DIR = Path("rules")
DEFAULT_PACK = "ofac"

# Raise when a change to `rules/engine.py` alters what a pack concludes. It is
# part of `rule_pack_hash`, and so of every `decision_id`. 4: stakes as ranges,
# and the measures a pack tests (Step 16). 5: a name match blocks only when a
# listed corroborator agrees and none conflicts (Step 19). 6: programs, control
# that blocks and holdings of related holders (Step 20). 7: a control chain is its
# first party's when it crosses control before another flagged party, so one more
# designation never clears it; exposure and evidence without enumerating paths (Step 23).
RULES_VERSION = 7

ThresholdPct = Annotated[Decimal, Field(gt=0, le=100)]

_PACK_NAME = re.compile(r"^[a-z0-9_]+$")

# What a designation of a program does under a pack: it seeds the blocked set
# (`block`), the possibly-blocked set only (`review`), or nothing (`ignore`).
ProgramTreatment = Literal["block", "review", "ignore"]
RelatedTreatment = Literal["review", "ignore"]


class UnknownRulePack(LookupError):
    pass


class ProgramRule(BaseModel):
    """A program glob (`fnmatch`, case-sensitive: `EU-*`) and what its designations do."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    program: NonEmptyStr
    treat: ProgramTreatment


class RelatedAggregation(BaseModel):
    """Per basis of a RELATED_TO edge: whether the stakes of holders it joins are summed
    for review (`review`) or not (`ignore`). Read only when a pack does not add owners."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    family: RelatedTreatment
    associate: RelatedTreatment

    @property
    def reviewed(self) -> frozenset[str]:
        return frozenset(b for b in ("family", "associate") if getattr(self, b) == "review")


class RulePack(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: NonEmptyStr
    ownership_threshold_pct: ThresholdPct
    threshold_operator: Literal[">=", ">"]
    # False: no owner's stake is added to another's; the largest one is tested.
    aggregate_blocked_owners: bool
    # What a stake may be a stake of for the test: shares, or shares and votes. A
    # node meets the test on any one measure; measures are never added together.
    # A voting stake outside them that could meet the threshold is a control link.
    ownership_measures: list[Literal["equity", "voting"]] = Field(min_length=1)
    # Designations on these lists (`Sanction.list_source`) are the ones the pack applies.
    designation_lists: list[NonEmptyStr] = Field(min_length=1)
    # What a designation on those lists does, by its program: the first entry whose
    # glob matches wins, and a program no entry matches blocks. In order, so not sorted.
    programs: list[ProgramRule]
    other_designations: Literal["review", "ignore"]
    match_threshold: Confidence
    review_band_low: Confidence
    # What a fuzzy name match at or above `match_threshold` needs to block: at
    # least one of these agrees and none conflicts (`SanctionMatch.corroboration`).
    # Otherwise, or with a conflict at any score, it is possibly blocked, never
    # dropped. Empty asks for none.
    name_match_corroborators: list[Corroborator]
    presume_majority_for_consolidation: bool
    gap_scope: Literal["on_path", "any"]
    review_exposure_pct: ThresholdPct
    near_miss_pct: ThresholdPct
    control_link_review: bool
    control_link_scope: Literal["upstream", "target"]
    # A CONTROLS edge of one of these bases puts the controlled node in the set its
    # controller is in (basis CONTROL). Control of another basis stays a control link.
    control_blocks: list[ControlBasis]
    # Holders joined by a RELATED_TO edge, when `aggregate_blocked_owners` is false.
    aggregate_related: RelatedAggregation
    duplicate_link_review: bool
    max_depth: int = Field(ge=1)
    max_depth_down: int = Field(ge=0)
    # The simple paths a screen may enumerate inside one cycle (Step 23: paths are
    # otherwise counted, never enumerated).
    max_paths: int = Field(ge=1)
    # The shortest paths a memo shows from each designation that starts one.
    max_evidence_paths: int = Field(ge=1)
    # The one optional key: what a memo says about the pack's standing ("illustrative
    # — not validated by counsel"). Left out of the dump when absent, so a pack
    # without one hashes as it did before the key existed.
    label: NonEmptyStr | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator(
        "designation_lists", "ownership_measures", "name_match_corroborators", "control_blocks"
    )
    @classmethod
    def _sort_lists[T: str](cls, value: list[T]) -> list[T]:
        # A set: the order it is written in changes nothing, the hash included.
        return sorted(set(value))

    def treatment(self, program: str) -> ProgramTreatment:
        """What a designation of `program` on one of the pack's lists does."""
        for rule in self.programs:
            if fnmatchcase(program, rule.program):
                return rule.treat
        return "block"

    @property
    def name_match_requires_jurisdiction(self) -> bool:
        """Whether the pack asks a name match for a jurisdiction (the key before Step 19,
        read by the test oracle `tests/oracles/engine_v3.py`)."""
        return "jurisdiction" in self.name_match_corroborators

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        if self.review_band_low < LINK_FLOOR:
            # Silver stores no link below the floor, so a lower band would be silently empty.
            raise ValueError(f"review_band_low may not be below the link floor ({LINK_FLOOR})")
        if self.review_band_low > self.match_threshold:
            raise ValueError("review_band_low may not be above match_threshold")
        if self.near_miss_pct >= self.ownership_threshold_pct:
            raise ValueError("near_miss_pct must be below ownership_threshold_pct")
        if "equity" not in self.ownership_measures:
            raise ValueError("ownership_measures must include equity")
        return self

    @property
    def rule_pack_hash(self) -> str:
        """Over the parsed values, so a comment or a reformatted file changes nothing."""
        return sha256_hex([RULES_VERSION, self.model_dump()])


def pack_path(name: str) -> Path:
    """`ofac` -> `rules/ofac.yaml`. Raises `UnknownRulePack`."""
    path = RULES_DIR / f"{name}.yaml"
    if not _PACK_NAME.match(name) or not path.is_file():
        known = ", ".join(sorted(p.stem for p in RULES_DIR.glob("*.yaml"))) or "none"
        raise UnknownRulePack(f"No rule pack '{name}' (known packs: {known}).")
    return path


def load_rule_pack(path: Path) -> RulePack:
    """Load and validate a rule pack.

    Raises `OSError`, `yaml.YAMLError` or `pydantic.ValidationError`.
    """
    with path.open(encoding="utf-8") as f:
        return RulePack.model_validate(yaml.safe_load(f))
