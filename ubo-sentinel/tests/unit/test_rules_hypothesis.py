"""Properties of the rule engine over arbitrary graphs: cycles, parallel edges, unknown stakes."""

from collections import defaultdict
from decimal import Decimal
from fractions import Fraction

import networkx as nx
from conftest import PACK
from graphs import designated, edge, graph, over_100, upward_depths
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from oracles.engine_v3 import RuleEngine as RuleEngineV3
from oracles.path_engine import PathLimitExceeded as OraclePathLimit
from oracles.path_engine import RuleEngine as PathEngine

from ubo_sentinel.models.graph import upper_lower
from ubo_sentinel.models.relationship import Relationship
from ubo_sentinel.rules.engine import RuleEngine
from ubo_sentinel.rules.pack import RulePack

NODES = [f"N{i}" for i in range(6)]
TARGET = NODES[0]
SEVERITY = {"CLEAR": 0, "REVIEW": 1, "ESCALATE": 2}
# Stakes around the levels the pack tests, and some that only add up to one.
PERCENTAGES = [None, 10, 20, 25, 30, "49.9999", 50, "50.0001", 60, 100]

PACKS = st.builds(
    lambda **changes: RulePack.model_validate({**PACK.model_dump(), **changes}),
    threshold_operator=st.sampled_from([">=", ">"]),
    aggregate_blocked_owners=st.booleans(),
    presume_majority_for_consolidation=st.booleans(),
    gap_scope=st.sampled_from(["on_path", "any"]),
    control_link_scope=st.sampled_from(["upstream", "target"]),
    other_designations=st.sampled_from(["review", "ignore"]),
    # The engine before Step 19 read one flag; these lists ask it the same question
    # when only the jurisdiction is stated (the matches below).
    name_match_corroborators=st.sampled_from(
        [[], ["jurisdiction"], ["birth_year", "jurisdiction", "nationality"]]
    ),
)
# A list the shipped pack does not apply.
OTHER_LIST = "FX-EU-LIST"


@st.composite
def edge_lists(draw, ultimate=True):
    """Edges between distinct nodes, at most one per (pair, relation, ultimate)."""
    keys = draw(
        st.lists(
            st.tuples(
                st.sampled_from(NODES),
                st.sampled_from(NODES),
                st.sampled_from(["OWNS", "CONSOLIDATED_BY", "CONTROLS"]),
                st.booleans() if ultimate else st.just(False),
            ).filter(lambda key: key[0] != key[1]),
            unique=True,
            max_size=14,
        )
    )
    edges = []
    for upper, lower, rel, is_ultimate in keys:
        pct = None if rel == "CONTROLS" else draw(st.sampled_from(PERCENTAGES))
        edges.append(edge(upper, lower, pct, rel, is_ultimate and rel == "CONSOLIDATED_BY"))
    return list({item.id: item for item in edges}.values())


def stakes(edges):
    """(upper, lower) -> the pair's direct stake, worked out apart from the engine."""
    found = {}
    for item in edges:
        if item.rel_type != "CONTROLS" and item.pct is not None and not item.is_ultimate:
            pair = upper_lower(item)
            found[pair] = max(found.get(pair, Fraction(0)), Fraction(item.pct))
    return found


def subgraph_of(edges):
    """The part above the target, with the set-level gap Silver would have written."""
    above = set(upward_depths(TARGET, edges))
    kept = [item for item in edges if set(upper_lower(item)) <= above]
    totals = defaultdict(Fraction)
    for (_, lower), pct in stakes(kept).items():
        totals[lower] += pct
    over = [over_100(node) for node, total in totals.items() if total > 100]
    return graph(TARGET, kept, set_gaps=over)


@st.composite
def cases(draw, ultimate=True):
    subgraph = subgraph_of(draw(edge_lists(ultimate)))
    listed = draw(st.lists(st.sampled_from(sorted(subgraph.depth_up)), unique=True, max_size=3))
    kinds = st.sampled_from(
        ["own", "name", "name_abroad", "band", "refused", "inactive", "other_list"]
    )
    matches = []
    for node in listed:
        kind = draw(kinds)
        if kind == "own":
            matches.append(designated(node))
        elif kind == "name":
            matches.append(designated(node, by="L", confidence=0.95))
        elif kind == "name_abroad":
            matches.append(designated(node, by="L", confidence=0.95, jurisdictions_agree=False))
        elif kind == "other_list":
            matches.append(designated(node, list_source=OTHER_LIST))
        elif kind == "band":
            matches.append(designated(node, by="L", confidence=0.88))
        elif kind == "refused":
            matches.append(designated(node, by="L", match_type="REGISTRATION"))
        else:
            matches.append(designated(node, active=False))
    return subgraph, matches


def meets(pack, value):
    threshold = Fraction(pack.ownership_threshold_pct)
    return value > threshold if pack.threshold_operator == ">" else value >= threshold


def held(pack, subgraph, node, holders):
    """What `holders` own of `node` directly, under the pack's aggregation."""
    found = [
        pct for (u, lower), pct in stakes(subgraph.edges).items() if lower == node and u in holders
    ]
    if not found:
        return Fraction(0)
    return sum(found) if pack.aggregate_blocked_owners else max(found)


@given(cases(), PACKS)
@settings(max_examples=300, deadline=None)
def test_the_fix_point_ends_and_the_result_is_consistent(case, pack):
    subgraph, matches = case
    result = RuleEngine(pack).evaluate(subgraph, matches)

    blocked, possibly = set(result.blocked_set), set(result.possibly_blocked_set)
    assert not blocked & possibly
    assert blocked | possibly <= set(subgraph.depth_up)
    assert (result.recommendation == "ESCALATE") == (TARGET in blocked)
    if result.recommendation == "CLEAR":
        assert not any(gap.decision_relevant for gap in result.data_gaps)
        assert TARGET not in possibly
    for path in result.paths:
        assert path.node_ids[-1] == TARGET and len(set(path.node_ids)) == len(path.node_ids)


@given(cases(), PACKS)
@settings(max_examples=300, deadline=None)
def test_the_blocked_set_is_the_least_fixed_point(case, pack):
    subgraph, matches = case
    result = RuleEngine(pack).evaluate(subgraph, matches)
    blocked = set(result.blocked_set)
    seeds = {why.node_id for why in result.derivations if why.basis == "SEED"} & blocked

    # Closed: nothing outside the set meets the test from the owners inside it.
    for node in set(subgraph.depth_up) - blocked:
        assert not meets(pack, held(pack, subgraph, node, blocked))
    # Least: growing the set from the seeds alone arrives at the same set.
    grown = set(seeds)
    while True:
        more = {
            node
            for node in set(subgraph.depth_up) - grown
            if meets(pack, held(pack, subgraph, node, grown))
        }
        if not more:
            break
        grown |= more
    assert grown == blocked


@given(cases(), PACKS, st.randoms(use_true_random=False))
@settings(max_examples=200, deadline=None)
def test_the_result_does_not_depend_on_input_order(case, pack, random):
    subgraph, matches = case
    nodes, edges, shuffled = list(subgraph.nodes), list(subgraph.edges), list(matches)
    for items in (nodes, edges, shuffled):
        random.shuffle(items)
    again = subgraph.model_copy(update={"nodes": nodes, "edges": edges})
    engine = RuleEngine(pack)
    assert engine.evaluate(again, shuffled) == engine.evaluate(subgraph, matches)


@given(cases(), PACKS, st.data())
@settings(max_examples=300, deadline=None)
def test_one_more_blocked_party_never_lowers_the_recommendation(case, pack, data):
    subgraph, matches = case
    unlisted = sorted(set(subgraph.depth_up) - {match.entity_id for match in matches})
    if not unlisted:
        return
    engine = RuleEngine(pack)
    before = engine.evaluate(subgraph, matches)
    after = engine.evaluate(subgraph, [*matches, designated(data.draw(st.sampled_from(unlisted)))])
    assert SEVERITY[after.recommendation] >= SEVERITY[before.recommendation]
    assert set(after.blocked_set) >= set(before.blocked_set)


@given(cases(), PACKS)
@settings(max_examples=200, deadline=None)
def test_a_stricter_test_blocks_no_more(case, pack):
    subgraph, matches = case
    loose = RulePack.model_validate({**pack.model_dump(), "threshold_operator": ">="})
    strict = RulePack.model_validate({**pack.model_dump(), "threshold_operator": ">"})
    higher = RulePack.model_validate({**loose.model_dump(), "ownership_threshold_pct": 60})
    base = set(RuleEngine(loose).evaluate(subgraph, matches).blocked_set)
    assert set(RuleEngine(strict).evaluate(subgraph, matches).blocked_set) <= base
    assert set(RuleEngine(higher).evaluate(subgraph, matches).blocked_set) <= base


@given(cases(), PACKS)
@settings(max_examples=200, deadline=None)
def test_an_unconnected_component_changes_nothing(case, pack):
    subgraph, matches = case
    apart = [edge("Y", "Z", 100)]
    wider = graph(TARGET, [*subgraph.edges, *apart], set_gaps=subgraph.set_gaps)
    assert wider.down_ids == ["Y", "Z"]
    engine = RuleEngine(pack)
    result = engine.evaluate(wider, [*matches, designated("Y")])
    # Only the depth the wider graph was read to differs.
    same = engine.evaluate(subgraph, matches).model_copy(update={"max_depth": result.max_depth})
    assert result == same


@given(cases(ultimate=False), PACKS)
@settings(max_examples=300, deadline=None)
def test_exposure_equals_a_brute_force_count(case, pack):
    """Every simple ownership path from a blocked entity with no blocked entity after it."""
    subgraph, matches = case
    result = RuleEngine(pack).evaluate(subgraph, matches)
    blocked = set(result.blocked_set)
    if TARGET in blocked:
        assert result.effective_exposure.sum_pct is None
        return

    known = stakes(subgraph.edges)
    owned = nx.DiGraph()
    owned.add_nodes_from(subgraph.depth_up)
    owned.add_edges_from(upper_lower(e) for e in subgraph.edges if e.rel_type != "CONTROLS")
    values, unknown = [], False
    for start in blocked:
        for path in nx.all_simple_paths(owned, start, TARGET):
            pairs = list(zip(path[:-1], path[1:], strict=True))
            if set(path[1:]) & blocked:
                continue
            if all(pair in known for pair in pairs):
                value = Fraction(100)
                for pair in pairs:
                    value = value * known[pair] / 100
                values.append(value)
            else:
                unknown = True

    exposure = result.effective_exposure
    assert exposure.has_unknown == unknown
    if not values:
        assert exposure.sum_pct is None and exposure.max_pct is None
        return
    assert abs(Fraction(exposure.sum_pct) - sum(values)) < Fraction(1, 10000)
    assert abs(Fraction(exposure.max_pct) - max(values)) < Fraction(1, 10000)
    fired = "EFFECTIVE_EXPOSURE" in result.reasons
    assert fired == (sum(values) >= Fraction(pack.review_exposure_pct))


@settings(max_examples=150, deadline=None)
@given(cases(), PACKS)
def test_a_designation_on_another_list_never_blocks(case, pack):
    """Only the pack's lists block. Another list's designation can only add a reason to review."""
    subgraph, matches = case
    own = [m for m in matches if all(r.list_source != OTHER_LIST for r in m.sanction_records)]
    engine = RuleEngine(pack)
    result, without = engine.evaluate(subgraph, matches), engine.evaluate(subgraph, own)
    assert (result.blocked_set, result.possibly_blocked_set) == (
        without.blocked_set,
        without.possibly_blocked_set,
    )
    added = set(result.reasons) - set(without.reasons)
    assert added <= {"OTHER_REGIME_DESIGNATION"}
    if pack.other_designations == "ignore":
        assert result == without
    if added:
        assert (without.recommendation, result.recommendation) in {
            ("CLEAR", "REVIEW"),
            ("REVIEW", "REVIEW"),
        }


# --- Step 16: stakes as ranges, and votes ----------------------------------------------

MEASURED_PACKS = st.builds(
    lambda pack, measures: RulePack.model_validate(
        {**pack.model_dump(), "ownership_measures": measures}
    ),
    PACKS,
    st.sampled_from([["equity"], ["equity", "voting"]]),
)
# Ranges around the levels the packs test: (bounds, low, high).
RANGES = [
    ("[]", 25, 50),
    ("(]", 25, 50),
    ("()", 0, 10),
    ("(]", 50, 100),
    ("[]", 50, 100),
    ("[)", 40, 60),
    ("()", 40, 60),
    ("[]", 60, 75),
    ("(]", "49.9999", "50.0001"),
    ("[]", 10, 30),
]


@given(cases(), MEASURED_PACKS)
@settings(max_examples=400, deadline=None)
def test_on_point_stakes_the_engine_is_the_rules_version_3_engine(case, pack):
    """The oracle is the engine as it was before ranges (`tests/oracles/engine_v3.py`).

    Since RULES_VERSION 7 a control chain is its first party's when it crosses
    control before another flagged party; the oracle read a path only from the
    last flagged party. That rule only adds CONTROL_LINK findings, or edges to one.
    """
    subgraph, matches = case
    now = RuleEngine(pack).evaluate(subgraph, matches)
    then = RuleEngineV3(pack).evaluate(subgraph, matches)

    def chains(result):
        """Subject -> the edges its CONTROL_LINK findings cite (one per hop, or a chain)."""
        found = defaultdict(set)
        for f in result.findings:
            if f.code == "CONTROL_LINK":
                found[f.subject_id] |= set(f.edge_ids)
        return found

    ours, theirs = chains(now), chains(then)
    assert all(edges <= ours[subject] for subject, edges in theirs.items())
    others = [f for f in now.findings if f.code != "CONTROL_LINK"]
    assert others == [f for f in then.findings if f.code != "CONTROL_LINK"]
    if ours.keys() == theirs.keys():
        assert now.recommendation == then.recommendation
        assert now.reasons == then.reasons
    else:
        assert (then.recommendation, now.recommendation) in {("CLEAR", "REVIEW"), ("REVIEW",) * 2}
        assert set(now.reasons) - set(then.reasons) <= {"CONTROL_LINK"}
    assert (now.blocked_set, now.possibly_blocked_set) == (
        then.blocked_set,
        then.possibly_blocked_set,
    )
    assert now.data_gaps == then.data_gaps
    assert now.derivations == then.derivations
    assert now.effective_exposure == then.effective_exposure
    assert now.aggregate_pct == then.aggregate_pct


@st.composite
def ranged_cases(draw):
    """Graphs whose ownership stakes are points, ranges or unknown, of shares or of votes."""
    keys = draw(
        st.lists(
            st.tuples(
                st.sampled_from(NODES),
                st.sampled_from(NODES),
                st.sampled_from(["OWNS", "OWNS", "CONSOLIDATED_BY", "CONTROLS"]),
                st.sampled_from(["equity", "equity", "voting"]),
            ).filter(lambda key: key[0] != key[1]),
            unique=True,
            max_size=12,
        )
    )
    edges = []
    for upper, lower, rel, interest in keys:
        if rel == "CONTROLS":
            edges.append(edge(upper, lower, rel=rel))
            continue
        interest = interest if rel == "OWNS" else "equity"
        stake = draw(st.sampled_from([None, *PERCENTAGES[1:], *RANGES]))
        if isinstance(stake, tuple):
            edges.append(edge(upper, lower, rel=rel, stake=stake, interest=interest))
        else:
            edges.append(edge(upper, lower, stake, rel, interest=interest))
    subgraph = subgraph_of(list({item.id: item for item in edges}.values()))
    listed = draw(st.lists(st.sampled_from(sorted(subgraph.depth_up)), unique=True, max_size=3))
    matches = [
        designated(node) if draw(st.booleans()) else designated(node, by="L", confidence=0.88)
        for node in listed
    ]
    return subgraph, matches


def _inside(data, item):
    """A point of the edge's range."""
    low, high = Fraction(item.pct_low), Fraction(item.pct_high)
    points = [(low + high) / 2]
    if item.pct_bounds[0] == "[" and low > 0:
        points.append(low)
    if item.pct_bounds[1] == "]":
        points.append(high)
    if low < 50 < high:
        points.append(Fraction(50))
    value = data.draw(st.sampled_from(sorted(points)))
    return Decimal(value.numerator) / Decimal(value.denominator)


@given(ranged_cases(), MEASURED_PACKS, st.data())
@settings(max_examples=400, deadline=None)
def test_a_range_never_claims_more_than_its_values_would(case, pack, data):
    """Each range replaced by a point inside it: the same recommendation, or the range's
    is REVIEW. A range never escalates or clears where one of its values would not."""
    subgraph, matches = case
    ranged = RuleEngine(pack).evaluate(subgraph, matches)
    points = [
        Relationship.model_validate(
            {
                **item.model_dump(exclude={"pct_low", "pct_high", "pct_bounds"}),
                "pct": _inside(data, item),
            }
        )
        if item.is_range
        else item
        for item in subgraph.edges
    ]
    pointed = graph(TARGET, points, set_gaps=subgraph.set_gaps)
    result = RuleEngine(pack).evaluate(pointed, matches)
    assert ranged.recommendation in (result.recommendation, "REVIEW")
    assert set(ranged.blocked_set) <= set(result.blocked_set)
    assert set(result.blocked_set) <= set(ranged.blocked_set) | set(ranged.possibly_blocked_set)


# --- Step 20: packs that define regimes --------------------------------------------------

REGIME_PACKS = st.builds(
    lambda pack, related, blocks: RulePack.model_validate(
        {
            **pack.model_dump(),
            "aggregate_related": {"family": related, "associate": related},
            "control_blocks": blocks,
        }
    ),
    PACKS,
    st.sampled_from(["review", "ignore"]),
    st.sampled_from([[], ["directorship"]]),
)


@given(cases(), REGIME_PACKS, st.data())
@settings(max_examples=300, deadline=None)
def test_a_relation_never_blocks_and_never_clears(case, pack, data):
    """RELATED_TO edges between upward nodes: the blocked set is the same, and what
    changes is only that more may be reviewed."""
    subgraph, matches = case
    upward = sorted(subgraph.depth_up)
    pairs = data.draw(
        st.lists(
            st.tuples(st.sampled_from(upward), st.sampled_from(upward)).filter(
                lambda pair: pair[0] < pair[1]
            ),
            unique=True,
            max_size=4,
        )
    )
    related = [edge(a, b, rel="RELATED_TO") for a, b in pairs]
    wider = subgraph.model_copy(update={"edges": [*subgraph.edges, *related]})
    engine = RuleEngine(pack)
    before, after = engine.evaluate(subgraph, matches), engine.evaluate(wider, matches)
    assert after.blocked_set == before.blocked_set
    assert set(after.possibly_blocked_set) >= set(before.possibly_blocked_set)
    assert SEVERITY[after.recommendation] >= SEVERITY[before.recommendation]
    if pack.aggregate_blocked_owners or pack.aggregate_related.reviewed == frozenset():
        assert after == before


@given(cases(), PACKS)
@settings(max_examples=300, deadline=None)
def test_control_that_blocks_only_adds_to_the_sets(case, pack):
    """Blocking on a kind of control never takes a node out of a set, and never
    lowers the recommendation below what control as a link gave."""
    subgraph, matches = case
    linked = RuleEngine(pack).evaluate(subgraph, matches)
    blocking = RulePack.model_validate({**pack.model_dump(), "control_blocks": ["directorship"]})
    result = RuleEngine(blocking).evaluate(subgraph, matches)
    assert set(result.blocked_set) >= set(linked.blocked_set)
    flagged = set(result.blocked_set) | set(result.possibly_blocked_set)
    assert flagged >= set(linked.blocked_set) | set(linked.possibly_blocked_set)
    if linked.recommendation == "ESCALATE":
        assert result.recommendation == "ESCALATE"


# --- Step 23: no path enumerated outside a cycle ------------------------------------------


def _same_as_the_enumerating_engine(subgraph, matches, pack):
    """The engine and the one that enumerates every simple path (`tests/oracles/
    path_engine.py`) agree wherever the oracle stays within `max_paths`."""
    try:
        then = PathEngine(pack).evaluate(subgraph, matches)
    except OraclePathLimit:
        assume(False)
    now = RuleEngine(pack).evaluate(subgraph, matches)
    assert now.recommendation == then.recommendation
    assert now.reasons == then.reasons
    assert (now.blocked_set, now.possibly_blocked_set) == (
        then.blocked_set,
        then.possibly_blocked_set,
    )
    assert now.data_gaps == then.data_gaps
    assert now.effective_exposure == then.effective_exposure
    assert now.findings == then.findings
    assert now.derivations == then.derivations
    assert now.stake_coverage == then.stake_coverage
    # Every path the oracle tells, counted; the shortest shown, each one of the oracle's.
    assert now.paths_total == len(then.paths)
    assert set(map(str, now.paths)) <= set(map(str, then.paths))
    starts = {path.node_ids[0] for path in then.paths}
    for start in starts:
        theirs = [p for p in then.paths if p.node_ids[0] == start]
        ours = [p for p in now.paths if p.node_ids[0] == start]
        assert len(ours) == min(len(theirs), pack.max_evidence_paths)
        shortest = sorted(theirs, key=lambda p: (len(p.node_ids), p.node_ids))
        assert sorted(map(str, ours)) == sorted(map(str, shortest[: len(ours)]))


@given(cases(), REGIME_PACKS, st.integers(min_value=1, max_value=3))
@settings(max_examples=500, deadline=None)
def test_counting_paths_gives_what_enumerating_them_gave(case, pack, shown):
    """Random graphs with cycles, parallel edges and ultimate-parent shortcuts."""
    subgraph, matches = case
    pack = RulePack.model_validate({**pack.model_dump(), "max_evidence_paths": shown})
    _same_as_the_enumerating_engine(subgraph, matches, pack)


@given(ranged_cases(), MEASURED_PACKS)
@settings(max_examples=300, deadline=None)
def test_counting_paths_gives_what_enumerating_them_gave_on_ranges(case, pack):
    subgraph, matches = case
    _same_as_the_enumerating_engine(subgraph, matches, pack)


@st.composite
def cyclic_cases(draw):
    """Dense graphs over few nodes: most have a cycle, many several."""
    nodes = NODES[:5]
    keys = draw(
        st.lists(
            st.tuples(st.sampled_from(nodes), st.sampled_from(nodes)).filter(
                lambda key: key[0] != key[1]
            ),
            unique=True,
            min_size=6,
            max_size=16,
        )
    )
    edges = [
        edge(u, v, draw(st.sampled_from(PERCENTAGES)), draw(st.sampled_from(["OWNS", "CONTROLS"])))
        for u, v in keys
    ]
    edges = [e if e.rel_type == "OWNS" else edge(*upper_lower(e), rel="CONTROLS") for e in edges]
    subgraph = subgraph_of(list({item.id: item for item in edges}.values()))
    listed = draw(st.lists(st.sampled_from(sorted(subgraph.depth_up)), unique=True, max_size=3))
    matches = [
        designated(node) if draw(st.booleans()) else designated(node, by="L", confidence=0.88)
        for node in listed
    ]
    return subgraph, matches


@given(cyclic_cases(), REGIME_PACKS)
@settings(max_examples=400, deadline=None)
def test_counting_paths_gives_what_enumerating_them_gave_on_cycles(case, pack):
    subgraph, matches = case
    _same_as_the_enumerating_engine(subgraph, matches, pack)
