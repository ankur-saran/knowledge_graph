"""The rule engine: which entities are blocked, and what to recommend for the target.

It reads one `SubGraph` and the designations that reach it, and nothing else:
no database, no clock. Every threshold comes from the rule pack.

The legal test is a fix-point. An entity is blocked when the blocked entities
that own it directly hold enough of it; a stake held through an entity that is
not blocked does not count. Effective exposure is a risk signal beside that
test, never a substitute for it.

A stake is an interval (Step 16): a point, or a range a source states ("more
than 25 % but not more than 50 %"). An entity is blocked only when every value
of its holders' stake meets the test, and possibly blocked when only some do.
A pack tests one or more measures (shares, votes); an entity meets the test on
any one of them, and measures are never added together.

A pack may also define its regime (Step 20): what each program of its lists
does (`programs`), which kinds of control put the controlled entity in its
controller's set (`control_blocks`), and whether holders joined by a family or
associate relation are reviewed together (`aggregate_related`). A RELATED_TO
edge is never a hop: it is read only between two holders of one entity.
"""

import heapq
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_UP, Decimal, localcontext
from fractions import Fraction
from pathlib import Path

from ubo_sentinel.models.canonical import DECIMAL_QUANTUM
from ubo_sentinel.models.engine_config import EngineConfig, engine_config
from ubo_sentinel.models.entity import Entity
from ubo_sentinel.models.evidence import (
    DataGap,
    EffectiveExposure,
    EvidencePath,
    GapCode,
    ReasonCode,
)
from ubo_sentinel.models.graph import SanctionMatch, SubGraph, upper_lower
from ubo_sentinel.models.provenance import Provenance
from ubo_sentinel.models.relationship import (
    GRAPH_RELATIONS,
    RELATED,
    TRUSTEE_BASIS,
    Relationship,
)
from ubo_sentinel.models.rule_result import (
    BlockSet,
    DerivationBasis,
    NodeDerivation,
    ReasonFinding,
    RuleResult,
    StakeCoverage,
)
from ubo_sentinel.models.sanction import Sanction
from ubo_sentinel.rules.pack import RulePack, load_rule_pack

OWNERSHIP_RELATIONS = frozenset({"OWNS", "CONSOLIDATED_BY"})
# An LEI record in one of these states is no longer kept up to date, or was
# replaced or withdrawn, so what it says of the entity may be out of date.
UNMAINTAINED_LEI_STATUSES = frozenset({"LAPSED", "RETIRED", "MERGED", "DUPLICATE", "ANNULLED"})

_RELATION_ORDER = {"OWNS": 0, "CONSOLIDATED_BY": 1, "CONTROLS": 2}


class PathLimitExceeded(RuntimeError):
    """A cycle above the target holds more simple paths than one screen may enumerate."""


# --- stakes ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Stake:
    """A stake as an interval of exact values, each end in it or not.

    A point is a closed interval of width 0. On a point every test below gives
    the answer the one figure gave before ranges.
    """

    low: Fraction
    high: Fraction
    low_closed: bool = True
    high_closed: bool = True

    @classmethod
    def point(cls, value: Fraction) -> "Stake":
        return cls(value, value)

    @classmethod
    def of(cls, edge: Relationship) -> "Stake | None":
        """The edge's stake; None when it states none."""
        if edge.pct_low is None or edge.pct_high is None or edge.pct_bounds is None:
            return None
        bounds = edge.pct_bounds
        return cls(
            Fraction(edge.pct_low),
            Fraction(edge.pct_high),
            bounds[0] == "[",
            bounds[1] == "]",
        )

    @property
    def is_point(self) -> bool:
        return self.low == self.high

    @property
    def bounds(self) -> str:
        return ("[" if self.low_closed else "(") + ("]" if self.high_closed else ")")

    def every_meets(self, operator: str, threshold: Fraction) -> bool:
        """True when every value of the stake meets `operator threshold`."""
        if operator == ">":
            return self.low > threshold or (self.low == threshold and not self.low_closed)
        return self.low >= threshold

    def some_meets(self, operator: str, threshold: Fraction) -> bool:
        """True when some value of the stake meets `operator threshold`."""
        if operator == ">":
            return self.high > threshold
        return self.high > threshold or (self.high == threshold and self.high_closed)

    def rank(self) -> tuple[Fraction, bool, Fraction, bool]:
        """The order of size: the high end first, then the low end."""
        return (self.high, self.high_closed, self.low, self.low_closed)


def stake_sum(stakes: list[Stake]) -> Stake:
    """Lows add and highs add; an end is closed only if every addend's is."""
    return Stake(
        sum((item.low for item in stakes), Fraction(0)),
        sum((item.high for item in stakes), Fraction(0)),
        all(item.low_closed for item in stakes),
        all(item.high_closed for item in stakes),
    )


def stake_max(stakes: list[Stake]) -> Stake:
    """The largest low and the largest high, each closed if any stake at that value is."""
    low = max(item.low for item in stakes)
    high = max(item.high for item in stakes)
    return Stake(
        low,
        high,
        any(item.low_closed for item in stakes if item.low == low),
        any(item.high_closed for item in stakes if item.high == high),
    )


def stake_product(stakes: list[Stake]) -> Stake:
    """What a chain of stakes comes to of the last entity, in percent."""
    low, high = Fraction(100), Fraction(100)
    for item in stakes:
        low, high = low * item.low / 100, high * item.high / 100
    return Stake(
        low,
        high,
        all(item.low_closed for item in stakes),
        all(item.high_closed for item in stakes),
    )


def _largest(found: Iterable[tuple[Stake, Relationship]]) -> tuple[Stake, Relationship] | None:
    return max(found, key=lambda item: (item[0].rank(), item[1].id), default=None)


@dataclass(frozen=True)
class Hop:
    """Every edge between one upper node and one lower node, read as one link.

    Parallel edges describe one holding: several sources, or a direct and an
    ultimate-parent record of the same pair. They are never added together. A
    hop holds one stake for each measure the pack tests: the largest stated on it.
    """

    upper: str
    lower: str
    edges: tuple[Relationship, ...]
    # (measure, the largest known direct stake on it, the edge that states it).
    stakes: tuple[tuple[str, Stake, Relationship], ...]
    # Ownership edges that say nothing about a direct stake: a majority is presumed.
    presumed_edges: tuple[Relationship, ...]
    # `CONTROLS` edges, and stakes of a measure the pack does not test that could
    # meet its threshold or are of unknown size (votes under an equity-only pack).
    # A `CONTROLS` edge of a basis the pack's `control_blocks` lists is not here.
    control_edges: tuple[Relationship, ...]
    # `CONTROLS` edges of a basis in `control_blocks`: the lower node joins the set
    # the upper node is in (Step 20).
    blocking_edges: tuple[Relationship, ...]
    ownership: bool
    # True when only ultimate-parent records join the pair.
    ultimate_only: bool
    # The edge an evidence path cites for this hop.
    edge: Relationship

    @property
    def edge_ids(self) -> list[str]:
        return [edge.id for edge in self.edges]

    def stake(self, measure: str) -> tuple[Stake, Relationship] | None:
        for name, stake, edge in self.stakes:
            if name == measure:
                return stake, edge
        return None

    @property
    def largest(self) -> tuple[Stake, Relationship] | None:
        """The largest stake on any measure: what exposure multiplies along a path."""
        return _largest((stake, edge) for _, stake, edge in self.stakes)


def _hop(upper: str, lower: str, edges: list[Relationship], pack: RulePack) -> Hop | None:
    """The hop the pack reads between two nodes; None when it reads none of their edges."""
    measures = pack.ownership_measures
    threshold = Fraction(pack.ownership_threshold_pct)
    edges = sorted(edges, key=lambda edge: edge.id)
    ownership = [edge for edge in edges if edge.rel_type in OWNERSHIP_RELATIONS]
    measured = [edge for edge in ownership if edge.interest in measures]
    unmeasured_control = []
    for edge in ownership:
        if edge.interest in measures:
            continue
        stake = Stake.of(edge)
        # A stake the pack does not test is a control link when it could meet the
        # threshold, or is of unknown size; one too small to is nothing to the pack.
        if stake is None or stake.some_meets(pack.threshold_operator, threshold):
            unmeasured_control.append(edge)
    kept = [
        edge
        for edge in edges
        if edge.rel_type not in OWNERSHIP_RELATIONS
        or edge in measured
        or edge in unmeasured_control
    ]
    if not kept:
        return None
    # An ultimate parent's percentage is not a direct stake in the entity.
    stated = [edge for edge in measured if edge.stated and not edge.is_ultimate]
    stakes = []
    for measure in measures:
        found = _largest(
            (stake, edge)
            for edge in stated
            if edge.interest == measure and (stake := Stake.of(edge)) is not None
        )
        if found is not None:
            stakes.append((measure, *found))
    largest = _largest((stake, edge) for _, stake, edge in stakes)
    stake_edge = largest[1] if largest else None
    blocking = tuple(
        edge for edge in kept if edge.rel_type == "CONTROLS" and edge.basis in pack.control_blocks
    )
    cited = min(
        kept,
        key=lambda edge: (
            edge is not stake_edge,
            edge.is_ultimate,
            _RELATION_ORDER[edge.rel_type],
            edge.id,
        ),
    )
    return Hop(
        upper=upper,
        lower=lower,
        edges=tuple(kept),
        stakes=tuple(stakes),
        presumed_edges=tuple(edge for edge in measured if edge not in stated),
        control_edges=tuple(
            edge
            for edge in kept
            if (edge.rel_type == "CONTROLS" and edge not in blocking) or edge in unmeasured_control
        ),
        blocking_edges=blocking,
        ownership=bool(measured),
        ultimate_only=all(edge.is_ultimate for edge in kept),
        edge=cited,
    )


@dataclass(frozen=True)
class _Holding:
    """What some holders own of one node directly on one measure, and the hops that say so."""

    measure: str
    stake: Stake
    hops: tuple[Hop, ...]

    @property
    def edges(self) -> list[Relationship]:
        return [found[1] for hop in self.hops if (found := hop.stake(self.measure))]


def _decimal(value: Fraction, up: bool = False) -> Decimal:
    """An exact value as a 4-place Decimal, for reporting. Tests compare the exact value.

    A figure, or the low end of a range, is rounded down, so it never reads as
    meeting a level it did not meet; the high end of a range is rounded up, so
    it never reads as short of one it reaches.
    """
    with localcontext() as context:
        context.prec = 60
        exact = Decimal(value.numerator) / Decimal(value.denominator)
        return exact.quantize(DECIMAL_QUANTUM, rounding=ROUND_UP if up else ROUND_DOWN)


def _reported(stake: Stake | None) -> tuple[Decimal | None, Decimal | None, str | None]:
    """(the figure, or a range's low end; a range's high end; its bounds) for reporting."""
    if stake is None:
        return None, None, None
    if stake.is_point:
        return _decimal(stake.low), None, None
    return _decimal(stake.low), _decimal(stake.high, up=True), stake.bounds


@dataclass
class _Members:
    """A blocked or possibly-blocked set, with why each node is in it."""

    block_set: BlockSet
    why: dict[str, NodeDerivation] = field(default_factory=dict)

    def add(
        self,
        node_id: str,
        basis: DerivationBasis,
        round_: int,
        stake: Stake | None = None,
        edges: list[Relationship] | None = None,
        sanction_ids: list[str] | None = None,
    ) -> None:
        low, high, bounds = _reported(stake)
        self.why[node_id] = NodeDerivation(
            node_id=node_id,
            block_set=self.block_set,
            basis=basis,
            round=round_,
            aggregate_pct=low,
            aggregate_pct_high=high,
            pct_bounds=bounds,
            edge_ids=[edge.id for edge in edges or []],
            sanction_ids=sanction_ids or [],
        )


def is_control_hop(hop: Hop) -> bool:
    """A hop of control only, that the pack reviews: control it blocks on is applied."""
    return not hop.ownership and bool(hop.control_edges)


# --- the paths to the target, without enumerating them (Step 23) --------------------------

# A key of the condensed graph: ("n", node) for a node alone in its component; for a
# node of a cycle, ("in", node) where a path enters it and ("out", node) where it leaves.
Key = tuple[str, str]


@dataclass(frozen=True)
class _Segment:
    """An edge of the condensed graph: one hop between components, or a simple path
    inside a cycle from the node it entered at to the node it leaves from (no hop
    when the two are one node)."""

    tail: Key
    head: Key
    hops: tuple[Hop, ...]


@dataclass(frozen=True)
class _Flow:
    """What the paths from one key to the target come to, for exposure.

    Each path's value is the product of its hops' stakes, as a fraction of one;
    `low` and `high` are taken over the paths whose every hop states a stake.
    """

    reaches: bool = False
    # Some path holds a hop with no stake.
    unknown: bool = False
    staked: bool = False
    sum_low: Fraction = Fraction(0)
    sum_high: Fraction = Fraction(0)
    max_low: Fraction = Fraction(0)
    max_high: Fraction = Fraction(0)
    low_closed: bool = True
    high_closed: bool = True


_AT_TARGET = _Flow(True, False, True, Fraction(1), Fraction(1), Fraction(1), Fraction(1))


def _components(out: dict[str, list[Hop]]) -> dict[str, int]:
    """Node -> the number of its strongly connected component (Tarjan's, iterative)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    component: dict[str, int] = {}
    number = 0
    for root in sorted(out):
        if root in index:
            continue
        work = [(root, iter(out[root]))]
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        while work:
            node_id, hops = work[-1]
            pushed = False
            for hop in hops:
                lower = hop.lower
                if lower not in index:
                    index[lower] = low[lower] = len(index)
                    stack.append(lower)
                    on_stack.add(lower)
                    work.append((lower, iter(out[lower])))
                    pushed = True
                    break
                if lower in on_stack:
                    low[node_id] = min(low[node_id], index[lower])
            if pushed:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node_id])
            if low[node_id] == index[node_id]:
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component[member] = number
                    if member == node_id:
                        break
                number += 1
    return component


class _Dag:
    """The simple paths to the target, as the paths of a DAG.

    The hops that may lead to the target (none from the target itself) are
    condensed into strongly connected components. A simple path to the target is
    then exactly one path of this DAG: it crosses each component once, by a
    simple path inside it. So a sum, a count or a set over the paths is taken by
    dynamic programming over the segments, and simple paths are enumerated only
    inside a cycle, within a step budget.
    """

    def __init__(
        self,
        assets: dict[str, list[Hop]],
        target: str,
        keep: Callable[[Hop], bool],
        budget: int,
        message: str,
    ) -> None:
        self.target = target
        self.target_key: Key = ("n", target)
        into: dict[str, list[Hop]] = defaultdict(list)
        for node_id, hops in assets.items():
            if node_id != target:
                for hop in hops:
                    if keep(hop):
                        into[hop.lower].append(hop)
        # Every node that reaches the target by the hops kept.
        reach, todo = {target}, [target]
        while todo:
            for hop in into[todo.pop()]:
                if hop.upper not in reach:
                    reach.add(hop.upper)
                    todo.append(hop.upper)
        self.nodes = reach
        out = {
            node_id: [hop for hop in assets.get(node_id, ()) if keep(hop) and hop.lower in reach]
            for node_id in reach
        }
        out[target] = []
        component = _components(out)
        size: dict[int, int] = defaultdict(int)
        for node_id in reach:
            size[component[node_id]] += 1
        self.cyclic = {node_id for node_id in reach if size[component[node_id]] > 1}

        segments: list[_Segment] = []
        for node_id in sorted(reach):
            for hop in out[node_id]:
                if component[hop.lower] != component[node_id]:
                    segments.append(_Segment(self.leave(node_id), self.enter(hop.lower), (hop,)))
        steps = 0
        for start in sorted(self.cyclic):
            stack: list[tuple[str, tuple[Hop, ...]]] = [(start, ())]
            while stack:
                node_id, hops = stack.pop()
                steps += 1
                if steps > budget:
                    raise PathLimitExceeded(message)
                segments.append(_Segment(("in", start), ("out", node_id), hops))
                seen = {start, *(hop.lower for hop in hops)}
                for hop in reversed(out[node_id]):
                    if hop.lower not in seen and component[hop.lower] == component[start]:
                        stack.append((hop.lower, (*hops, hop)))

        leaving: dict[Key, list[_Segment]] = defaultdict(list)
        for segment in segments:
            leaving[segment.tail].append(segment)
        order = _heads_first(leaving, self.target_key)
        # A node of a cycle may be left only towards nodes of its own cycle: its "out"
        # key then leads nowhere. Every key kept reaches the target.
        alive = {self.target_key}
        for key in order:
            if any(segment.head in alive for segment in leaving[key]):
                alive.add(key)
        self.leaving = {
            key: [segment for segment in leaving[key] if segment.head in alive]
            for key in order
            if key in alive
        }
        self.order = [key for key in order if key in alive]
        self.segments = [segment for key in self.order for segment in self.leaving[key]]

    def enter(self, node_id: str) -> Key:
        return ("in", node_id) if node_id in self.cyclic else ("n", node_id)

    def leave(self, node_id: str) -> Key:
        return ("out", node_id) if node_id in self.cyclic else ("n", node_id)

    def start(self, node_id: str) -> Key | None:
        """The key a path from the node starts at; None when it reaches no target."""
        return self.enter(node_id) if node_id in self.nodes else None

    def forward(
        self, keys: Iterable[Key], usable: Callable[[_Segment], bool] = lambda _: True
    ) -> list[_Segment]:
        """The usable segments reached from `keys` by usable segments."""
        todo = list(keys)
        seen, found = set(todo), []
        while todo:
            for segment in self.leaving.get(todo.pop(), ()):
                if usable(segment):
                    found.append(segment)
                    if segment.head not in seen:
                        seen.add(segment.head)
                        todo.append(segment.head)
        return found

    def counts(self) -> dict[Key, int]:
        """Key -> the number of simple paths from it to the target."""
        count = {self.target_key: 1}
        for key in self.order:
            if key != self.target_key:
                count[key] = sum(count[segment.head] for segment in self.leaving[key])
        return count

    def shortest(self, node_id: str, limit: int) -> list[tuple[tuple[str, ...], tuple[Hop, ...]]]:
        """Up to `limit` paths from the node to the target: fewest hops, then node ids.

        A best-first search over the DAG, bounded by each key's distance to the
        target, which is exact here: every key reaches the target.
        """
        distance = {self.target_key: 0}
        for key in self.order:
            if key != self.target_key:
                distance[key] = min(
                    len(segment.hops) + distance[segment.head] for segment in self.leaving[key]
                )
        start = self.start(node_id)
        if start is None:
            return []
        found: list[tuple[tuple[str, ...], tuple[Hop, ...]]] = []
        pushed = 0
        heap: list[tuple[int, tuple[str, ...], Key, int, tuple[Hop, ...]]] = [
            (distance[start], (node_id,), start, 0, ())
        ]
        while heap and len(found) < limit:
            _, nodes, key, _, hops = heapq.heappop(heap)
            if key == self.target_key:
                found.append((nodes, hops))
                continue
            for segment in self.leaving[key]:
                pushed += 1
                more = (*hops, *segment.hops)
                heapq.heappush(
                    heap,
                    (
                        len(more) + distance[segment.head],
                        (*nodes, *(hop.lower for hop in segment.hops)),
                        segment.head,
                        pushed,
                        more,
                    ),
                )
        return found


def _heads_first(leaving: dict[Key, list[_Segment]], target_key: Key) -> list[Key]:
    """Every key, each after every key its segments lead to (the target first)."""
    keys = set(leaving) | {target_key}
    keys |= {segment.head for segments in leaving.values() for segment in segments}
    waiting = {key: len(leaving.get(key, ())) for key in keys}
    entering: dict[Key, list[Key]] = defaultdict(list)
    for key, segments in leaving.items():
        for segment in segments:
            entering[segment.head].append(key)
    ready = sorted(key for key, count in waiting.items() if count == 0)
    order: list[Key] = []
    while ready:
        key = ready.pop()
        order.append(key)
        for tail in entering[key]:
            waiting[tail] -= 1
            if waiting[tail] == 0:
                ready.append(tail)
    return order


def _factor(segment: _Segment) -> Stake | None:
    """A segment's stakes multiplied, as a fraction of one (low, high and their bounds);
    None when a hop states no stake."""
    low, high, low_closed, high_closed = Fraction(1), Fraction(1), True, True
    for hop in segment.hops:
        largest = hop.largest
        if largest is None:
            return None
        stake = largest[0]
        low, high = low * stake.low / 100, high * stake.high / 100
        low_closed, high_closed = low_closed and stake.low_closed, high_closed and stake.high_closed
    return Stake(low, high, low_closed, high_closed)


def _combine(items: Iterable[tuple[Stake | None, _Flow]]) -> _Flow:
    """A key's flow from its segments: each a factor (None when a hop states no
    stake) and the flow of the key it leads to, which reaches the target."""
    unknown = staked = reaches = False
    sum_low = sum_high = max_low = max_high = Fraction(0)
    low_closed = high_closed = True
    for factor, head in items:
        reaches = True
        if factor is None:
            unknown = True
            continue
        unknown = unknown or head.unknown
        if not head.staked:
            continue
        staked = True
        sum_low += factor.low * head.sum_low
        sum_high += factor.high * head.sum_high
        max_low = max(max_low, factor.low * head.max_low)
        max_high = max(max_high, factor.high * head.max_high)
        low_closed = low_closed and factor.low_closed and head.low_closed
        high_closed = high_closed and factor.high_closed and head.high_closed
    return _Flow(
        reaches, unknown, staked, sum_low, sum_high, max_low, max_high, low_closed, high_closed
    )


class RuleEngine:
    def __init__(self, pack: RulePack, config: EngineConfig | None = None) -> None:
        self.pack = pack
        self.rule_pack_hash = pack.rule_pack_hash
        self.steps_per_path = (config or engine_config()).query.component_steps_per_path

    @classmethod
    def load(cls, path: Path) -> "RuleEngine":
        return cls(load_rule_pack(path))

    def evaluate(self, subgraph: SubGraph, sanction_matches: list[SanctionMatch]) -> RuleResult:
        """Screen `subgraph.target_id`. Raises `PathLimitExceeded`."""
        return _Evaluation(self.pack, subgraph, sanction_matches, self.steps_per_path).result()


def in_scope(pack: RulePack, match: SanctionMatch) -> list[Sanction]:
    """The match's active designations on a list the pack applies."""
    lists = set(pack.designation_lists)
    return [r for r in match.sanction_records if r.is_active and r.list_source in lists]


def other_regime(pack: RulePack, match: SanctionMatch) -> list[Sanction]:
    """The match's active designations on lists the pack does not apply."""
    lists = set(pack.designation_lists)
    return [r for r in match.sanction_records if r.is_active and r.list_source not in lists]


def applied(pack: RulePack, match: SanctionMatch) -> list[Sanction]:
    """The match's designations the pack applies: on its lists, of a program it does not ignore."""
    return [r for r in in_scope(pack, match) if pack.treatment(r.program) != "ignore"]


def not_applied(pack: RulePack, match: SanctionMatch) -> list[Sanction]:
    """The match's designations on the pack's lists of a program the pack ignores."""
    return [r for r in in_scope(pack, match) if pack.treatment(r.program) == "ignore"]


def classify_match(pack: RulePack, match: SanctionMatch) -> BlockSet | None:
    """How strongly the match ties the designations the pack applies to its node.

    The strength of the match alone: what its programs do is `match_effect()`.
    A review-band match is `POSSIBLY_BLOCKED` here whatever its program.
    """
    return _classify(pack, match) if applied(pack, match) else None


def match_effect(pack: RulePack, match: SanctionMatch) -> BlockSet | None:
    """What the match does under the pack: its strength, capped by its programs.

    It blocks only when the match would and one of its applied designations is
    of a program the pack blocks; a program the pack reviews seeds the
    possibly-blocked set only.
    """
    strength = classify_match(pack, match)
    if strength == "BLOCKED" and not _blocking(pack, match):
        return "POSSIBLY_BLOCKED"
    return strength


def _blocking(pack: RulePack, match: SanctionMatch) -> list[Sanction]:
    """The applied designations of a program the pack blocks."""
    return [r for r in applied(pack, match) if pack.treatment(r.program) == "block"]


def classify_other_regime(pack: RulePack, match: SanctionMatch) -> BlockSet | None:
    """What the match's designations on other lists would do under the pack's test."""
    return _classify(pack, match) if other_regime(pack, match) else None


def _classify(pack: RulePack, match: SanctionMatch) -> BlockSet | None:
    """How strongly the match ties a designation to its node, whatever the list."""
    if match.designated_entity_id == match.entity_id:
        # The node's own designation, however its record was joined to it.
        return "BLOCKED"
    if match.match_type != "FUZZY_NAME":
        # It crossed a link made of an identifier that the merge guard would not
        # merge on: the identifier is contested, so the match is neither proof nor nothing.
        return "POSSIBLY_BLOCKED"
    if match.confidence >= pack.match_threshold:
        found = [match.corroboration[name] for name in pack.name_match_corroborators]
        if "CONFLICT" in found:
            # Both records state a birth year, a nationality or a jurisdiction, and
            # they differ: likely a homonym. Capped at a review, never dropped.
            return "POSSIBLY_BLOCKED"
        if pack.name_match_corroborators and "AGREE" not in found:
            # A name and nothing else in common: a homonym abroad is as likely.
            return "POSSIBLY_BLOCKED"
        return "BLOCKED"
    if match.confidence >= pack.review_band_low:
        return "POSSIBLY_BLOCKED"
    return None


class _Evaluation:
    """One run of the rules over one subgraph."""

    def __init__(
        self,
        pack: RulePack,
        subgraph: SubGraph,
        matches: list[SanctionMatch],
        steps_per_path: int,
    ) -> None:
        self.pack = pack
        self.steps_per_path = steps_per_path
        self.subgraph = subgraph
        self.target = subgraph.target_id
        # Context below the target takes no part in the rules.
        self.upward = set(subgraph.depth_up)
        self.nodes: dict[str, Entity] = {n.id: n for n in subgraph.nodes if n.id in self.upward}
        self.matches = sorted(
            (match for match in matches if match.entity_id in self.upward),
            key=SanctionMatch.sort_key,
        )
        self.threshold = Fraction(pack.ownership_threshold_pct)

        pairs: dict[tuple[str, str], list[Relationship]] = defaultdict(list)
        # A RELATED_TO edge between two upward nodes: never a hop, read only to
        # join two holders of one node (`aggregate_related`).
        self.related: list[Relationship] = []
        for edge in subgraph.edges:
            upper, lower = upper_lower(edge)
            if upper not in self.upward or lower not in self.upward:
                continue
            if edge.rel_type == RELATED:
                self.related.append(edge)
            elif edge.rel_type in GRAPH_RELATIONS:
                pairs[upper, lower].append(edge)
        self.edges = [edge for edges in pairs.values() for edge in edges]
        self.owners: dict[str, list[Hop]] = defaultdict(list)
        self.assets: dict[str, list[Hop]] = defaultdict(list)
        for (upper, lower), edges in sorted(pairs.items()):
            hop = _hop(upper, lower, edges, pack)
            if hop is not None:
                self.owners[lower].append(hop)
                self.assets[upper].append(hop)
        # The paths to the target, condensed (Step 23): over every hop, and over the
        # hops that are not ultimate-parent records alone. A party that reaches the
        # target without such a shortcut is read over the second: its paths that use
        # one restate the direct chain.
        budget = pack.max_paths * steps_per_path
        message = (
            f"A cycle above {self.target} holds more simple paths than {pack.max_paths}"
            " allows one screen to enumerate (rule pack 'max_paths')."
        )
        self.full = _Dag(self.assets, self.target, lambda hop: True, budget, message)
        shortcut = any(hop.ultimate_only for hops in self.assets.values() for hop in hops)
        self.direct = (
            _Dag(self.assets, self.target, lambda hop: not hop.ultimate_only, budget, message)
            if shortcut
            else self.full
        )

    # --- seeds -----------------------------------------------------------------------------

    def _seeds(
        self, other_lists: bool = False
    ) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """Node -> the sanction ids that seed it, for the blocked and the possibly-blocked set.

        The designations on the pack's lists, or with `other_lists` those on the
        lists it does not apply.
        """
        found: dict[BlockSet, dict[str, list[str]]] = {"BLOCKED": {}, "POSSIBLY_BLOCKED": {}}
        for match in self.matches:
            if other_lists:
                block_set = classify_other_regime(self.pack, match)
                records = other_regime(self.pack, match)
            else:
                # A designation of a program the pack reviews seeds the possibly-
                # blocked set only; one it ignores seeds nothing.
                block_set = match_effect(self.pack, match)
                records = (
                    _blocking(self.pack, match)
                    if block_set == "BLOCKED"
                    else applied(self.pack, match)
                )
            if block_set is not None:
                ids = [record.id for record in records]
                found[block_set].setdefault(match.entity_id, []).extend(ids)
        blocked = found["BLOCKED"]
        review = {n: ids for n, ids in found["POSSIBLY_BLOCKED"].items() if n not in blocked}
        return blocked, review

    def _other_regime(
        self, in_b: set[str], in_p: set[str]
    ) -> tuple[NodeDerivation | None, list[str]]:
        """Would the designations on every list catch the target where the pack's lists do not?

        The pack's test is run again with the other lists' designations added to
        its own. Returns the target's derivation in that run and the other lists'
        sanction ids, when it puts the target in a stricter set than the pack's
        lists do; otherwise (None, []).
        """
        other_b, other_p = self._seeds(other_lists=True)
        if not other_b and not other_p:
            return None, []
        own_b, own_p = self._seeds()
        seeds_b = {n: own_b.get(n, []) + other_b.get(n, []) for n in own_b.keys() | other_b}
        seeds_p = {
            n: own_p.get(n, []) + other_p.get(n, [])
            for n in (own_p.keys() | other_p) - seeds_b.keys()
        }
        blocked = self._blocked(seeds_b)
        all_b = set(blocked.why)
        possibly = self._possibly_blocked(
            {n: ids for n, ids in seeds_p.items() if n not in all_b}, all_b
        )
        target = self.target
        if target in all_b and target not in in_b:
            why = blocked.why[target]
        elif target in possibly.why and target not in in_b | in_p:
            why = possibly.why[target]
        else:
            return None, []
        cited = sorted({i for ids in (*other_b.values(), *other_p.values()) for i in ids})
        return why, cited

    # --- the fix-points --------------------------------------------------------------------

    def _every(self, stake: Stake) -> bool:
        return stake.every_meets(self.pack.threshold_operator, self.threshold)

    def _some(self, stake: Stake) -> bool:
        return stake.some_meets(self.pack.threshold_operator, self.threshold)

    def _holding(self, node_id: str, holders: set[str]) -> _Holding | None:
        """What `holders` own of the node directly, on the measure that tells most.

        For each measure the pack tests, the holders' stakes are added together
        or the largest is taken, as the pack says. The measure reported is the
        one whose stake meets the test for every value, else for some, else the
        largest; equity before votes on a tie. None when no holder has a stake.
        """
        found = []
        for order, measure in enumerate(self.pack.ownership_measures):
            hops = [hop for hop in self.owners[node_id] if hop.upper in holders]
            held = [(hop, item[0]) for hop in hops if (item := hop.stake(measure)) is not None]
            if not held:
                continue
            stakes = [stake for _, stake in held]
            if self.pack.aggregate_blocked_owners:
                total, used = stake_sum(stakes), [hop for hop, _ in held]
            else:
                total = stake_max(stakes)
                used = [
                    hop for hop, stake in held if stake.low == total.low or stake.high == total.high
                ]
            rank = (self._every(total), self._some(total), total.rank(), -order)
            found.append((rank, _Holding(measure, total, tuple(used))))
        return max(found, key=lambda item: item[0])[1] if found else None

    def _blocked(self, seeds: dict[str, list[str]]) -> _Members:
        """The least set that holds the seeds and every entity they block in turn."""
        members = _Members("BLOCKED")
        for node_id, sanction_ids in sorted(seeds.items()):
            members.add(node_id, "SEED", 0, sanction_ids=sanction_ids)
        round_ = 0
        while True:
            round_ += 1
            holders = set(members.why)
            added = False
            # Every node is tested against the set as the round began, so the
            # round a node joins in does not depend on the order of the nodes.
            for node_id in sorted(self.upward - holders):
                holding = self._holding(node_id, holders)
                if holding is not None and self._every(holding.stake):
                    members.add(node_id, "AGGREGATE", round_, holding.stake, holding.edges)
                    added = True
                elif control := self._blocking_control(node_id, holders):
                    members.add(node_id, "CONTROL", round_, edges=control)
                    added = True
            if not added:
                return members

    def _blocking_control(self, node_id: str, holders: set[str]) -> list[Relationship]:
        """The edges of a kind of control the pack blocks on, from `holders` into the node."""
        return [
            edge
            for hop in self.owners[node_id]
            if hop.upper in holders
            for edge in hop.blocking_edges
        ]

    def _related_holding(
        self, node_id: str, holders: set[str]
    ) -> tuple[_Holding, list[Relationship]] | None:
        """The summed stakes of holders joined by RELATED_TO edges the pack reviews.

        Only when the pack does not add every holder's stake. Holders are joined
        when a reviewed RELATED_TO edge runs between two of them, and in turn
        (a group); each group's stakes are added on each measure. Returns the
        group whose sum tells most, when some value of it meets the test, with
        the RELATED_TO edges that join it; else None.
        """
        reviewed = self.pack.aggregate_related.reviewed
        if self.pack.aggregate_blocked_owners or not reviewed:
            return None
        hops = {hop.upper: hop for hop in self.owners[node_id] if hop.upper in holders}
        joins = [
            edge
            for edge in self.related
            if edge.basis in reviewed and edge.subject_id in hops and edge.object_id in hops
        ]
        if not joins:
            return None
        group = {upper: upper for upper in hops}

        def root(node: str) -> str:
            while group[node] != node:
                node = group[node]
            return node

        for edge in sorted(joins, key=lambda item: item.id):
            a, b = sorted((root(edge.subject_id), root(edge.object_id)))
            group[b] = a
        members: dict[str, list[str]] = defaultdict(list)
        for upper in sorted(hops):
            members[root(upper)].append(upper)
        found = []
        for uppers in members.values():
            if len(uppers) < 2:
                continue
            for order, measure in enumerate(self.pack.ownership_measures):
                held = [
                    (hops[upper], item[0])
                    for upper in uppers
                    if (item := hops[upper].stake(measure)) is not None
                ]
                if len(held) < 2:
                    continue
                total = stake_sum([stake for _, stake in held])
                if not self._some(total):
                    continue
                edges = [
                    edge for edge in joins if edge.subject_id in uppers and edge.object_id in uppers
                ]
                rank = (self._every(total), total.rank(), -order, uppers)
                holding = _Holding(measure, total, tuple(hop for hop, _ in held))
                found.append((rank, holding, edges))
        if not found:
            return None
        _, holding, edges = max(found, key=lambda item: item[0])
        return holding, edges

    def _possibly_blocked(self, seeds: dict[str, list[str]], blocked: set[str]) -> _Members:
        members = _Members("POSSIBLY_BLOCKED")
        for node_id, sanction_ids in sorted(seeds.items()):
            members.add(node_id, "SEED", 0, sanction_ids=sanction_ids)
        round_ = 0
        while True:
            round_ += 1
            holders = blocked | set(members.why)
            added = False
            for node_id in sorted(self.upward - holders):
                presumed = [
                    edge
                    for hop in self.owners[node_id]
                    if hop.upper in holders
                    for edge in hop.presumed_edges
                ]
                if presumed and self.pack.presume_majority_for_consolidation:
                    members.add(node_id, "PRESUMED_MAJORITY", round_, edges=presumed)
                    added = True
                    continue
                holding = self._holding(node_id, holders)
                if holding is not None and self._every(holding.stake):
                    members.add(node_id, "AGGREGATE", round_, holding.stake, holding.edges)
                    added = True
                elif holding is not None and self._some(holding.stake):
                    # Some values of a stated range meet the test and others do not.
                    members.add(node_id, "RANGE", round_, holding.stake, holding.edges)
                    added = True
                elif control := self._blocking_control(node_id, holders):
                    members.add(node_id, "CONTROL", round_, edges=control)
                    added = True
                elif related := self._related_holding(node_id, holders):
                    # Related holders whose stakes together would meet the test: a
                    # relation is not proof of a joint arrangement, so a review.
                    joint, joins = related
                    members.add(
                        node_id, "RELATED_AGGREGATE", round_, joint.stake, [*joint.edges, *joins]
                    )
                    added = True
            if not added:
                return members

    # --- paths, without enumerating them (Step 23) -----------------------------------------

    def _grouped(self, starts: Iterable[str]) -> list[tuple[_Dag, list[str]]]:
        """The starts that reach the target, by the condensed graph each is read over."""
        direct = sorted(s for s in starts if s in self.direct.nodes)
        rest = sorted(s for s in starts if s not in self.direct.nodes and s in self.full.nodes)
        if self.direct is self.full:
            return [(self.full, direct)] if direct else []
        return [(dag, group) for dag, group in ((self.direct, direct), (self.full, rest)) if group]

    def _on_path(self, starts: set[str]) -> tuple[set[str], dict[tuple[str, str], Hop]]:
        """The nodes and hops on some path from a start down to the target."""
        nodes: set[str] = set()
        hops: dict[tuple[str, str], Hop] = {}
        for dag, group in self._grouped(starts):
            nodes.update(group)
            for segment in dag.forward(dag.enter(s) for s in group):
                for hop in segment.hops:
                    hops[hop.upper, hop.lower] = hop
                    nodes.add(hop.lower)
        return nodes, hops

    def _evidence(self, seeds: set[str]) -> tuple[list[EvidencePath], int]:
        """Up to `max_evidence_paths` shortest paths per seed, and how many paths there are."""
        shown: list[EvidencePath] = []
        total = 0
        for dag, group in self._grouped(seeds):
            count = dag.counts()
            for seed in group:
                total += count[dag.enter(seed)]
                for nodes, hops in dag.shortest(seed, self.pack.max_evidence_paths):
                    shown.append(
                        EvidencePath(node_ids=list(nodes), edge_ids=[hop.edge.id for hop in hops])
                    )
        return shown, total

    def _exposure(
        self, blocked: set[str]
    ) -> tuple[EffectiveExposure, Stake | None, list[Relationship]]:
        """Exposure, its exact sum, and the edges of the paths it was taken over.

        A path counts from the last blocked entity on it: that entity is blocked
        in full, so what blocked parties above it hold of it adds nothing. So the
        paths are those from a blocked node over ownership hops into no blocked
        node, and their products are summed by dynamic programming. A hop counts
        its largest stake on any measure the pack tests.
        """
        if self.target in blocked:
            # The legal test has decided; exposure is a signal for targets it has not.
            return EffectiveExposure(), None, []

        def usable(segment: _Segment) -> bool:
            return all(hop.ownership and hop.lower not in blocked for hop in segment.hops)

        starts: list[_Flow] = []
        edges: dict[str, Relationship] = {}
        for dag, group in self._grouped(blocked):
            flow = {dag.target_key: _AT_TARGET}
            for key in dag.order:
                if key != dag.target_key:
                    flow[key] = _combine(
                        (factor, flow[segment.head])
                        for segment in dag.leaving[key]
                        if usable(segment) and flow[segment.head].reaches
                        for factor in (_factor(segment),)
                    )
            keys = [dag.enter(s) for s in group]
            starts += [flow[key] for key in keys]
            counted = {key for key, item in flow.items() if item.reaches}
            for segment in dag.forward(keys, lambda s, ok=counted: usable(s) and s.head in ok):
                edges.update((hop.edge.id, hop.edge) for hop in segment.hops)
        cited = [edges[i] for i in sorted(edges)]
        unknown = any(item.unknown for item in starts)
        staked = [item for item in starts if item.staked]
        if not staked:
            return EffectiveExposure(has_unknown=unknown), None, cited
        total = Stake(
            100 * sum((item.sum_low for item in staked), Fraction(0)),
            100 * sum((item.sum_high for item in staked), Fraction(0)),
            all(item.low_closed for item in staked),
            all(item.high_closed for item in staked),
        )
        # Every path's value is a point exactly when the sums of both ends are equal.
        ranged = total.low != total.high
        exposure = EffectiveExposure(
            max_pct=_decimal(100 * max(item.max_low for item in staked)),
            sum_pct=_decimal(total.low),
            has_unknown=unknown,
            max_pct_high=_decimal(100 * max(item.max_high for item in staked), up=True)
            if ranged
            else None,
            sum_pct_high=_decimal(total.high, up=True) if ranged else None,
        )
        return exposure, total, cited

    def _chains(self, flagged: set[str]) -> dict[str, list[Relationship]]:
        """Flagged party -> the edges of its control chains to the target.

        A path is a chain of its first party when it crosses a control link
        before it reaches another flagged party (the hop into that party
        included); past one, the chain is that party's. Found by propagation over
        two states: not yet armed, armed.
        """
        target = self.target
        chains: dict[str, list[Relationship]] = {}
        for dag, group in self._grouped(flagged):
            if not any(is_control_hop(hop) for segment in dag.segments for hop in segment.hops):
                continue

            def step(segment: _Segment) -> int | None:
                """From the unarmed state: armed (1), still unarmed (0), or no chain (None)."""
                for hop in segment.hops:
                    if is_control_hop(hop):
                        return 1
                    if hop.lower in flagged and hop.lower != target:
                        return None
                return 0

            moves = {id(segment): step(segment) for segment in dag.segments}
            # Unarmed at the key, a chain still reaches the target from it.
            can: dict[Key, bool] = {dag.target_key: False}
            for key in dag.order:
                if key != dag.target_key:
                    can[key] = any(
                        moves[id(segment)] == 1 or (moves[id(segment)] == 0 and can[segment.head])
                        for segment in dag.leaving[key]
                    )
            for start in group:
                key = dag.enter(start)
                if not can[key]:
                    continue
                edges: dict[str, Relationship] = {}
                armed: set[Key] = set()
                todo, seen = [key], {key}
                while todo:
                    for segment in dag.leaving[todo.pop()]:
                        move = moves[id(segment)]
                        if move == 1:
                            armed.add(segment.head)
                        elif move != 0 or not can[segment.head]:
                            continue
                        elif segment.head not in seen:
                            seen.add(segment.head)
                            todo.append(segment.head)
                        edges.update((hop.edge.id, hop.edge) for hop in segment.hops)
                # Armed, every path on to the target is part of the chain.
                for segment in dag.forward(armed):
                    edges.update((hop.edge.id, hop.edge) for hop in segment.hops)
                chains[start] = [edges[i] for i in sorted(edges)]
        return chains

    # --- gaps ------------------------------------------------------------------------------

    def _gaps(
        self,
        on_path_nodes: set[str],
        on_path_hops: dict[tuple[str, str], Hop],
        blocked: set[str],
        by_range: set[str],
    ) -> list[DataGap]:
        on_path_edges = {edge_id for hop in on_path_hops.values() for edge_id in hop.edge_ids}
        every = self.pack.gap_scope == "any"
        measures = set(self.pack.ownership_measures)
        gaps: dict[tuple, DataGap] = {}

        def add(code: GapCode, subject_id: str, provenance: Provenance, relevant: bool) -> None:
            gap = DataGap(
                code=code, subject_id=subject_id, decision_relevant=relevant, provenance=provenance
            )
            gaps[gap.sort_key()] = gap

        for edge in self.edges:
            # A stake held as trustee (Step 21) is counted as the trustee's, the
            # cautious side; whom it is held for is not known.
            if edge.rel_type == "OWNS" and edge.basis == TRUSTEE_BASIS:
                add("TRUST_HOLDING", edge.id, edge.provenance, every or edge.id in on_path_edges)
            # A control link, or a stake of a measure the pack does not test, has no
            # percentage the pack reads, so its absence is not a gap.
            if edge.rel_type not in OWNERSHIP_RELATIONS or edge.interest not in measures:
                continue
            if not edge.stated:
                add("NULL_PCT_EDGE", edge.id, edge.provenance, every or edge.id in on_path_edges)
            elif edge.is_range:
                # It decides where the range alone makes the node it leads into possibly blocked.
                relevant = every or upper_lower(edge)[1] in by_range
                add("PCT_RANGE", edge.id, edge.provenance, relevant)
        # An as-of screen (Step 22) states what it could not know: an edge or an
        # applied designation whose source states no period was read as in force,
        # the cautious side, on a date it may not have been.
        if self.subgraph.as_of is not None:
            for edge in self.edges:
                if not edge.has_period:
                    add(
                        "HISTORY_UNKNOWN",
                        edge.id,
                        edge.provenance,
                        every or edge.id in on_path_edges,
                    )
            for match in self.matches:
                for record in applied(self.pack, match):
                    if not record.has_period:
                        relevant = every or match.entity_id in on_path_nodes
                        add("HISTORY_UNKNOWN", match.entity_id, record.provenance, relevant)
        for record in self.subgraph.reporting_exceptions:
            if record.entity_id in self.upward:
                relevant = every or record.entity_id in on_path_nodes
                add("REPORTING_EXCEPTION", record.entity_id, record.provenance, relevant)
        for node_id, node in self.nodes.items():
            if node.lei_status in UNMAINTAINED_LEI_STATUSES:
                add("LAPSED_LEI", node_id, node.provenance, every or node_id in on_path_nodes)
        for match in self.matches:
            in_band = classify_match(self.pack, match) == "POSSIBLY_BLOCKED"
            if in_band and match.entity_id not in blocked:
                record = applied(self.pack, match)[0]
                relevant = every or match.entity_id in on_path_nodes
                add("REVIEW_BAND_MATCH", match.entity_id, record.provenance, relevant)
            # A designation the pack's programs leave out, listed as not applied.
            # It never decides: the pack says what its regime is.
            if _classify(self.pack, match) is not None:
                for record in not_applied(self.pack, match):
                    add("PROGRAM_NOT_APPLIED", match.entity_id, record.provenance, False)
        for gap in self.subgraph.set_gaps:
            if gap.subject_id in self.upward:
                add(
                    gap.code,
                    gap.subject_id,
                    gap.provenance,
                    every or gap.subject_id in on_path_nodes,
                )
        # An owner beyond the depth limit is unknown, and unknown is never a silent CLEAR.
        for node_id in self.subgraph.truncated_at:
            add("DEPTH_LIMIT_REACHED", node_id, self.nodes[node_id].provenance, True)
        if self.pack.duplicate_link_review:
            for link in self.subgraph.links:
                # Only designations cross a link. The other record's owners are
                # outside this graph unless the record itself is in it.
                if (
                    link.node_id in self.upward
                    and link.linked_node_id not in self.upward
                    and link.linked_has_upstream
                    and link.confidence >= self.pack.review_band_low
                ):
                    add(
                        "POSSIBLE_DUPLICATE",
                        link.node_id,
                        self.nodes[link.node_id].provenance,
                        True,
                    )
        return list(gaps.values())

    @staticmethod
    def _stake_coverage(on_path_hops: dict[tuple[str, str], Hop]) -> StakeCoverage:
        """The ownership hops on the paths: with an exact stake, a range, or none."""
        counts = {"exact": 0, "range": 0, "none": 0}
        for hop in on_path_hops.values():
            if not hop.ownership:
                continue
            stakes = [stake for _, stake, _ in hop.stakes]
            if any(stake.is_point for stake in stakes):
                counts["exact"] += 1
            elif stakes:
                counts["range"] += 1
            else:
                counts["none"] += 1
        return StakeCoverage(**counts)

    # --- the recommendation ------------------------------------------------------------------

    def result(self) -> RuleResult:
        pack, target = self.pack, self.target
        blocked_seeds, review_seeds = self._seeds()
        blocked = self._blocked(blocked_seeds)
        in_b = set(blocked.why)
        # A node the legal test blocks is blocked, whatever a weaker match says of it.
        review_seeds = {n: ids for n, ids in review_seeds.items() if n not in in_b}
        possibly = self._possibly_blocked(review_seeds, in_b)
        in_p = set(possibly.why)
        by_range = {n for n, why in possibly.why.items() if why.basis == "RANGE"}

        flagged = in_b | in_p
        on_path_nodes, on_path_hops = self._on_path(flagged)
        exposure, exposure_sum, exposure_edges = self._exposure(in_b)
        gaps = self._gaps(on_path_nodes, on_path_hops, in_b, by_range)
        direct = self._holding(target, in_b - {target})

        findings: list[ReasonFinding] = []

        def found(
            code: ReasonCode,
            subject_id: str = target,
            stake: Stake | None = None,
            edges: Iterable[Relationship] = (),
            sanction_ids: Iterable[str] = (),
        ) -> None:
            low, high, bounds = _reported(stake)
            findings.append(
                ReasonFinding(
                    code=code,
                    subject_id=subject_id,
                    pct=low,
                    pct_high=high,
                    pct_bounds=bounds,
                    edge_ids=[edge.id for edge in edges],
                    sanction_ids=list(sanction_ids),
                )
            )

        def derived(code: ReasonCode, why: NodeDerivation, sanction_ids: list[str]) -> None:
            findings.append(
                ReasonFinding(
                    code=code,
                    subject_id=target,
                    pct=why.aggregate_pct,
                    pct_high=why.aggregate_pct_high,
                    pct_bounds=why.pct_bounds,
                    edge_ids=why.edge_ids,
                    sanction_ids=sanction_ids,
                )
            )

        def at_least(stake: Stake, level: Decimal) -> bool:
            # A risk signal fires on the cautious side: some value reaches the level.
            return stake.some_meets(">=", Fraction(level))

        if target in in_b:
            recommendation = "ESCALATE"
            holding = direct
            still: NodeDerivation | None = blocked.why[target]
            if target in blocked_seeds:
                found("DIRECT_DESIGNATION", sanction_ids=blocked_seeds[target])
                # Would the target stay blocked if its own designation were lifted?
                others = {n: ids for n, ids in blocked_seeds.items() if n != target}
                without = self._blocked(others).why
                still = without.get(target)
                holding = (
                    self._holding(target, set(without) - {target}) if still is not None else None
                )
            if still is not None and still.basis == "CONTROL":
                # Blocked by a kind of control the pack blocks on: the control
                # link is the reason, from each controller that holds it.
                control = [e for e in self.edges if e.id in set(still.edge_ids)]
                for upper in sorted({upper_lower(edge)[0] for edge in control}):
                    edges = [edge for edge in control if upper_lower(edge)[0] == upper]
                    found("CONTROL_LINK", subject_id=upper, edges=edges)
            elif holding is not None:
                found("DERIVED_50PCT", stake=holding.stake, edges=holding.edges)
        else:
            if target in in_p:
                why = possibly.why[target]
                derived("POSSIBLY_BLOCKED", why, why.sanction_ids)
            # The sum over paths: the largest single path understates a holding
            # that is split across vehicles.
            if exposure_sum is not None and at_least(exposure_sum, pack.review_exposure_pct):
                found("EFFECTIVE_EXPOSURE", stake=exposure_sum, edges=exposure_edges)
            if direct is not None and at_least(direct.stake, pack.near_miss_pct):
                found("NEAR_MISS_AGGREGATE", stake=direct.stake, edges=direct.edges)
            for subject_id in sorted({gap.subject_id for gap in gaps if gap.decision_relevant}):
                found("DECISION_RELEVANT_GAP", subject_id=subject_id)
            if pack.other_designations == "review":
                why, cited = self._other_regime(in_b, in_p)
                if why is not None:
                    derived("OTHER_REGIME_DESIGNATION", why, cited)
            if pack.control_link_review:
                for hops in self.owners.values():
                    for hop in hops:
                        if (
                            hop.control_edges
                            and hop.upper in flagged
                            and on_path_hops.get((hop.upper, hop.lower)) is hop
                            and (pack.control_link_scope == "upstream" or hop.lower == target)
                        ):
                            found("CONTROL_LINK", subject_id=hop.upper, edges=hop.control_edges)
                # A blocked party whose path to the target crosses a control link is
                # reviewed, at either scope: a weaker match on the same party already
                # is (a review-band gap on its path), so a stronger one must never
                # clear the target. A path is a chain of its first party when it
                # crosses a control link before it reaches another flagged party
                # (the hop into that party included); past one, the chain is that
                # party's. So a party flagged later on a chain never clears it.
                reported = {f.subject_id for f in findings if f.code == "CONTROL_LINK"}
                chains = self._chains(flagged)
                for start in sorted(chains.keys() - reported):
                    found("CONTROL_LINK", subject_id=start, edges=chains[start])
            recommendation = "REVIEW" if findings else "CLEAR"

        # A path is told from the designation that starts it.
        paths, paths_total = self._evidence(set(blocked_seeds) | set(review_seeds))
        sources = {node.provenance.source for node in self.nodes.values()}
        sources.update(edge.provenance.source for edge in self.edges)
        sources.update(r.provenance.source for m in self.matches for r in m.sanction_records)
        aggregate, aggregate_high, aggregate_bounds = _reported(direct.stake if direct else None)
        return RuleResult(
            target_id=target,
            rule_pack_id=pack.id,
            rule_pack_hash=pack.rule_pack_hash,
            recommendation=recommendation,
            reasons=[finding.code for finding in findings],
            blocked_set=sorted(in_b),
            possibly_blocked_set=sorted(in_p),
            paths=paths,
            paths_total=paths_total,
            effective_exposure=exposure,
            data_gaps=gaps,
            aggregate_pct=aggregate if aggregate is not None else Decimal(0),
            aggregate_pct_high=aggregate_high,
            aggregate_pct_bounds=aggregate_bounds,
            findings=findings,
            derivations=[*blocked.why.values(), *possibly.why.values()],
            stake_coverage=self._stake_coverage(on_path_hops),
            max_depth=self.subgraph.max_depth_up,
            nodes_checked=len(self.nodes),
            edges_checked=len(self.edges),
            sources_checked=sorted(sources),
        )
