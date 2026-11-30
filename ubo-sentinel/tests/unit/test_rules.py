"""The rule pack, the rule engine and the evaluator."""

from decimal import Decimal
from fractions import Fraction

import pytest
import yaml
from conftest import PACK, T1, build_graph
from graphs import designated, edge, graph, link, over_100, reporting_exception
from pydantic import ValidationError
from typer.testing import CliRunner

from ubo_sentinel.cli.app import app
from ubo_sentinel.graph.store import GraphStore
from ubo_sentinel.models import EffectiveExposure
from ubo_sentinel.models.engine_config import engine_config
from ubo_sentinel.pipeline.entity_linking import LINK_FLOOR
from ubo_sentinel.rules import pack as pack_module
from ubo_sentinel.rules.engine import (
    PathLimitExceeded,
    RuleEngine,
    Stake,
    stake_max,
    stake_product,
    stake_sum,
)
from ubo_sentinel.rules.evaluator import compare, run_rules_suite, screen
from ubo_sentinel.rules.pack import (
    DEFAULT_PACK,
    RulePack,
    UnknownRulePack,
    load_rule_pack,
    pack_path,
)

runner = CliRunner()


def evaluate(subgraph, matches=(), **changes):
    """Run the OFAC pack, with `changes` to its keys, over a hand-built subgraph."""
    pack = RulePack.model_validate({**PACK.model_dump(), **changes})
    return RuleEngine(pack).evaluate(subgraph, list(matches))


def gaps_of(result):
    return {(gap.code, gap.subject_id, gap.decision_relevant) for gap in result.data_gaps}


# --- the rule pack ----------------------------------------------------------------------


def test_the_shipped_pack_loads():
    assert PACK.id == "ofac_50pct_v1"
    assert PACK.ownership_threshold_pct == Decimal(50) and PACK.threshold_operator == ">="
    assert PACK.review_band_low >= LINK_FLOOR
    assert len(PACK.rule_pack_hash) == 64


@pytest.mark.parametrize(
    "changes",
    [
        {"unknown_key": 1},
        # Silver stores no link below the floor, so the band would be silently empty.
        {"review_band_low": LINK_FLOOR - 0.01},
        {"review_band_low": 0.95},
        {"near_miss_pct": 50},
        {"threshold_operator": "=="},
        {"gap_scope": "none"},
        {"ownership_threshold_pct": 0},
        {"max_depth": 0},
        {"designation_lists": []},
        {"other_designations": "block"},
        # Step 20: a treatment is block, review or ignore; control blocks on a
        # kind of control only; a relation is reviewed or ignored.
        {"programs": [{"program": "EU-*", "treat": "escalate"}]},
        {"programs": [{"program": "", "treat": "block"}]},
        {"control_blocks": ["family"]},
        {"control_blocks": ["shareholding"]},
        {"aggregate_related": {"family": "block", "associate": "review"}},
        {"aggregate_related": {"family": "review"}},
    ],
    ids=lambda changes: next(iter(changes)),
)
def test_a_malformed_pack_is_rejected(changes):
    with pytest.raises(ValidationError):
        RulePack.model_validate({**PACK.model_dump(), **changes})


def test_the_order_of_the_lists_changes_nothing():
    turned = RulePack.model_validate(
        {**PACK.model_dump(), "designation_lists": list(reversed(PACK.designation_lists))}
    )
    assert turned.designation_lists == PACK.designation_lists
    assert turned.rule_pack_hash == PACK.rule_pack_hash


def test_a_pack_needs_every_key():
    # `label` is the one optional key: what a memo says of the pack's standing (Step 13).
    optional = {name for name, field in RulePack.model_fields.items() if not field.is_required()}
    assert optional == {"label"}
    for key in set(RulePack.model_fields) - optional:
        data = PACK.model_dump()
        del data[key]
        with pytest.raises(ValidationError):
            RulePack.model_validate(data)


def test_the_pack_hash_follows_values_not_formatting(tmp_path, monkeypatch):
    data = yaml.safe_load(pack_path(DEFAULT_PACK).read_text(encoding="utf-8"))
    reordered = tmp_path / "reordered.yaml"
    reordered.write_text(
        "# a comment\n" + yaml.safe_dump(dict(reversed(data.items()))), encoding="utf-8"
    )
    assert load_rule_pack(reordered).rule_pack_hash == PACK.rule_pack_hash

    changed = RulePack.model_validate({**PACK.model_dump(), "near_miss_pct": 41})
    assert changed.rule_pack_hash != PACK.rule_pack_hash

    # A change to the engine's logic is a change to what the pack concludes.
    before = PACK.rule_pack_hash
    monkeypatch.setattr(pack_module, "RULES_VERSION", pack_module.RULES_VERSION + 1)
    assert PACK.rule_pack_hash != before


def test_an_unknown_pack_name_is_refused():
    for name in ("nonesuch", "../ontology/ontology"):
        with pytest.raises(UnknownRulePack):
            pack_path(name)


# --- gold scenarios ---------------------------------------------------------------------


@pytest.fixture
def store(con, graph_t0):
    with GraphStore.open(graph_t0, con) as opened:
        yield opened


def test_every_rules_scenario_passes(store, gold):
    reports = run_rules_suite(store, RuleEngine(PACK), gold)
    assert len(reports) == len([scenario for scenario in gold if scenario.suite == "rules"])
    failed = {report.scenario_id: report.diffs for report in reports if not report.passed}
    assert not failed


def test_a_wrong_expectation_is_reported_field_by_field(store, gold):
    by_id = {scenario.id: scenario for scenario in gold}
    result = screen(store, RuleEngine(PACK), by_id["SCEN-05"].target_id)
    wrong = by_id["SCEN-05"].model_copy(
        update={"expected_reasons": ["EFFECTIVE_EXPOSURE"], "expected_gaps": []}
    )
    assert [diff.field for diff in compare(result, wrong).diffs] == ["reasons"]
    other = compare(result, by_id["SCEN-21"])
    assert {diff.field for diff in other.diffs} >= {"blocked", "exposure", "paths"}
    assert (other.paths_expected, other.paths_found) == (2, 0)


def test_a_deeper_screen_finds_the_owner_beyond_the_limit(store, gold):
    target = next(scenario.target_id for scenario in gold if scenario.id == "SCEN-22")
    engine = RuleEngine(PACK)
    assert screen(store, engine, target).recommendation == "REVIEW"
    deeper = screen(store, engine, target, max_depth=7)
    assert (deeper.recommendation, deeper.reasons) == ("ESCALATE", ["DERIVED_50PCT"])
    assert not deeper.data_gaps
    # One level is blocked in each round, from the designated owner down to the target.
    rounds = {why.node_id: why.round for why in deeper.derivations}
    assert sorted(rounds.values()) == list(range(7))
    assert (rounds["fx_list:s22-top"], rounds[target]) == (0, 6)


def test_a_clear_result_says_what_was_checked(store, gold):
    target = next(scenario.target_id for scenario in gold if scenario.id == "SCEN-01")
    result = screen(store, RuleEngine(PACK), target)
    assert result.recommendation == "CLEAR" and not result.reasons and not result.findings
    assert (result.max_depth, result.nodes_checked, result.edges_checked) == (5, 3, 2)
    assert result.sources_checked == ["fx_list", "fx_registry"]
    assert result.rule_pack_hash == PACK.rule_pack_hash


def test_the_changed_list_changes_the_recommendations(con, ontology, gold):
    build_graph(con, ontology)
    t1 = build_graph(con, ontology, T1)
    changing = [scenario for scenario in gold if scenario.expected_recommendation_t1]
    assert changing
    with GraphStore.open(t1, con) as store:
        for scenario in changing:
            result = screen(store, RuleEngine(PACK), scenario.target_id)
            assert result.recommendation == scenario.expected_recommendation_t1, scenario.id


# --- seeds ------------------------------------------------------------------------------


def test_a_designation_that_crossed_a_refused_merge_is_reviewed_not_blocking():
    """The merge guard would not merge on that identifier, so it proves nothing."""
    subgraph = graph("T", [edge("A", "T", 60)])
    result = evaluate(subgraph, [designated("A", by="X", match_type="REGISTRATION")])
    assert (result.blocked_set, result.possibly_blocked_set) == ([], ["A", "T"])
    assert result.recommendation == "REVIEW"
    assert result.reasons == ["DECISION_RELEVANT_GAP", "POSSIBLY_BLOCKED"]
    assert gaps_of(result) == {("REVIEW_BAND_MATCH", "A", True)}


def test_the_class_of_a_match_does_not_depend_on_how_its_record_was_joined():
    for match_type in ("DIRECT", "LEI", "REGISTRATION", "FUZZY_NAME"):
        result = evaluate(graph("T", []), [designated("T", match_type=match_type)])
        assert result.reasons == ["DIRECT_DESIGNATION"], match_type


def test_inactive_and_weak_matches_seed_nothing():
    subgraph = graph("T", [edge("A", "T", 60)])
    assert evaluate(subgraph, [designated("A", active=False)]).recommendation == "CLEAR"
    weak = designated("A", by="X", confidence=0.88)
    # Below the review band: nothing; inside it: possibly blocked.
    assert evaluate(subgraph, [weak], review_band_low=0.9).recommendation == "CLEAR"
    assert evaluate(subgraph, [weak]).possibly_blocked_set == ["A", "T"]


def test_a_blocking_match_outranks_a_review_band_match_on_one_node():
    subgraph = graph("T", [edge("A", "T", 60)])
    result = evaluate(subgraph, [designated("A"), designated("A", by="X", confidence=0.88)])
    assert result.blocked_set == ["A", "T"] and not result.data_gaps


def test_a_review_band_match_on_a_node_the_legal_test_blocks_adds_nothing():
    subgraph = graph("T", [edge("A", "X", 60), edge("X", "T", 10)])
    result = evaluate(subgraph, [designated("A"), designated("X", by="L", confidence=0.88)])
    assert (result.blocked_set, result.possibly_blocked_set) == (["A", "X"], [])
    assert result.recommendation == "CLEAR" and not result.data_gaps


def test_a_name_match_blocks_only_where_both_records_name_one_jurisdiction():
    subgraph = graph("T", [edge("A", "T", 60)])
    abroad = designated("A", by="X", confidence=0.95, jurisdictions_agree=False)
    result = evaluate(subgraph, [abroad])
    assert (result.blocked_set, result.possibly_blocked_set) == ([], ["A", "T"])
    assert result.recommendation == "REVIEW"
    assert gaps_of(result) == {("REVIEW_BAND_MATCH", "A", True)}
    # The same name with the same jurisdiction is proof.
    home = designated("A", by="X", confidence=0.95)
    assert evaluate(subgraph, [home]).blocked_set == ["A", "T"]
    # Without the requirement a name alone is enough.
    assert evaluate(subgraph, [abroad], name_match_corroborators=[]).blocked_set == ["A", "T"]


def _with(**states):
    return {
        "birth_year": "UNSTATED",
        "jurisdiction": "UNSTATED",
        "nationality": "UNSTATED",
    } | states


@pytest.mark.parametrize(
    ("states", "blocked"),
    [
        # One corroborator agrees and none conflicts: proof.
        ({"nationality": "AGREE"}, True),
        ({"birth_year": "AGREE", "jurisdiction": "AGREE"}, True),
        # Nothing stated beside the name: a homonym is as likely.
        ({}, False),
        # A conflict caps the match at a review, whatever agrees (SCEN-31).
        ({"jurisdiction": "AGREE", "birth_year": "CONFLICT"}, False),
        ({"jurisdiction": "AGREE", "nationality": "AGREE", "birth_year": "CONFLICT"}, False),
    ],
)
def test_a_name_match_blocks_when_a_corroborator_agrees_and_none_conflicts(states, blocked):
    subgraph = graph("T", [edge("A", "T", 60)])
    match = designated("A", by="X", confidence=0.95, corroboration=_with(**states))
    result = evaluate(subgraph, [match])
    if blocked:
        assert (result.blocked_set, result.possibly_blocked_set) == (["A", "T"], [])
    else:
        # Never dropped: the match stays, as a review-band one.
        assert (result.blocked_set, result.possibly_blocked_set) == ([], ["A", "T"])
        assert result.recommendation == "REVIEW"
        assert gaps_of(result) == {("REVIEW_BAND_MATCH", "A", True)}


def test_only_the_listed_corroborators_are_read():
    subgraph = graph("T", [edge("A", "T", 60)])
    conflict = designated("A", by="X", confidence=0.95, corroboration=_with(birth_year="CONFLICT"))
    agree = designated("A", by="X", confidence=0.95, corroboration=_with(nationality="AGREE"))
    # A pack that asks for jurisdiction only: a birth year is not read, nor a nationality.
    only = {"name_match_corroborators": ["jurisdiction"]}
    assert evaluate(subgraph, [conflict], **only).possibly_blocked_set == ["A", "T"]
    assert evaluate(subgraph, [agree], **only).possibly_blocked_set == ["A", "T"]
    # A pack that asks for none: the name alone blocks, a conflict unread.
    assert evaluate(subgraph, [conflict], name_match_corroborators=[]).blocked_set == ["A", "T"]


def test_a_conflict_never_raises_a_match_below_the_band():
    subgraph = graph("T", [edge("A", "T", 60)])
    low = designated("A", by="X", confidence=0.86, corroboration=_with(birth_year="CONFLICT"))
    result = evaluate(subgraph, [low], review_band_low=0.88, match_threshold=0.92)
    assert (result.blocked_set, result.possibly_blocked_set) == ([], [])


def test_the_shipped_packs_list_every_corroborator():
    for name in ("ofac", "uk_ofsi", "eu"):
        pack = load_rule_pack(pack_path(name))
        assert pack.name_match_corroborators == ["birth_year", "jurisdiction", "nationality"]


# --- the lists a pack applies ------------------------------------------------------------

OTHER_LIST = "FX-EU-LIST"


def test_a_designation_on_another_list_is_reviewed_not_blocking():
    subgraph = graph("T", [edge("A", "T", 60)])
    eu = designated("A", list_source=OTHER_LIST)
    result = evaluate(subgraph, [eu])
    assert (result.blocked_set, result.possibly_blocked_set) == ([], [])
    assert (result.recommendation, result.reasons) == ("REVIEW", ["OTHER_REGIME_DESIGNATION"])
    (finding,) = result.findings
    # It says what would block, with what: the other list's record and the stake.
    assert finding.sanction_ids == [eu.sanction_records[0].id]
    assert finding.edge_ids == [edge("A", "T", 60).id] and finding.pct == Decimal(60)
    # No gap: the match is not one the pack is unsure of.
    assert not result.data_gaps
    assert evaluate(subgraph, [eu], other_designations="ignore").recommendation == "CLEAR"


def test_another_lists_designation_reviews_only_what_the_packs_test_would_catch():
    # 20 %: the pack's own test would not block the target, so nothing to review.
    small = graph("T", [edge("A", "T", 20)])
    assert evaluate(small, [designated("A", list_source=OTHER_LIST)]).recommendation == "CLEAR"
    # The target itself on another list.
    result = evaluate(graph("T", []), [designated("T", list_source=OTHER_LIST)])
    assert result.reasons == ["OTHER_REGIME_DESIGNATION"]
    # Owned through a consolidation: possibly blocked under the pack's test.
    presumed = graph("T", [edge("A", "T", rel="CONSOLIDATED_BY")])
    assert evaluate(presumed, [designated("A", list_source=OTHER_LIST)]).reasons == [
        "OTHER_REGIME_DESIGNATION"
    ]


def test_another_list_adds_to_the_packs_own_designations():
    """30 % on the pack's list and 30 % on another: together they would block."""
    subgraph = graph("T", [edge("A", "T", 30), edge("B", "T", 30)])
    ofac, eu = designated("A"), designated("B", list_source=OTHER_LIST)
    result = evaluate(subgraph, [ofac, eu])
    assert result.blocked_set == ["A"] and result.recommendation == "REVIEW"
    assert "OTHER_REGIME_DESIGNATION" in result.reasons
    assert result.findings[-1].sanction_ids == [eu.sanction_records[0].id]
    # A target the pack's lists block is ESCALATE, and nothing else is said.
    both = evaluate(
        graph("T", [edge("A", "T", 60)]), [designated("A"), designated("A", list_source=OTHER_LIST)]
    )
    assert (both.recommendation, both.reasons) == ("ESCALATE", ["DERIVED_50PCT"])


def test_a_record_on_the_packs_list_decides_a_match_that_has_both():
    subgraph = graph("T", [edge("A", "T", 60)])
    match = designated("A")
    eu_record = match.sanction_records[0].model_copy(
        update={"id": "eu-record", "list_source": OTHER_LIST}
    )
    both = match.model_copy(update={"sanction_records": [*match.sanction_records, eu_record]})
    result = evaluate(subgraph, [both])
    assert result.blocked_set == ["A", "T"]
    derivation = next(d for d in result.derivations if d.node_id == "A")
    assert derivation.sanction_ids == [match.sanction_records[0].id]


# --- scope ------------------------------------------------------------------------------


def test_context_below_the_target_takes_no_part():
    subgraph = graph("T", [edge("T", "S", 100), edge("A", "T", 10)])
    assert subgraph.down_ids == ["S"]
    listed_subsidiary = evaluate(subgraph, [designated("S")])
    assert listed_subsidiary.recommendation == "CLEAR" and not listed_subsidiary.blocked_set
    assert evaluate(subgraph, [designated("T")]).blocked_set == ["T"]


# --- the legal test ---------------------------------------------------------------------


def test_stakes_through_an_unblocked_entity_do_not_count():
    subgraph = graph("T", [edge("A", "X", 40), edge("X", "T", 100)])
    result = evaluate(subgraph, [designated("A")])
    assert result.blocked_set == ["A"] and result.aggregate_pct == 0
    assert result.effective_exposure.sum_pct == 40


def test_the_operator_and_aggregation_are_the_packs():
    exactly = graph("T", [edge("A", "T", 30), edge("B", "T", 20)])
    both = [designated("A"), designated("B")]
    assert evaluate(exactly, both).recommendation == "ESCALATE"
    strict = evaluate(exactly, both, threshold_operator=">")
    assert (strict.recommendation, strict.aggregate_pct) == ("REVIEW", 50)
    assert "NEAR_MISS_AGGREGATE" in strict.reasons

    # Without aggregation the largest single stake is tested.
    alone = evaluate(exactly, both, aggregate_blocked_owners=False)
    assert (alone.recommendation, alone.aggregate_pct) == ("REVIEW", 30)
    majority = graph("T", [edge("A", "T", 55), edge("B", "T", 20)])
    assert evaluate(majority, both, aggregate_blocked_owners=False).blocked_set == ["A", "B", "T"]


def test_a_consolidation_edge_with_a_percentage_is_a_stake():
    subgraph = graph("T", [edge("A", "T", 80, rel="CONSOLIDATED_BY")])
    result = evaluate(subgraph, [designated("A")])
    assert (result.recommendation, result.reasons) == ("ESCALATE", ["DERIVED_50PCT"])


def test_a_designated_target_that_blocked_owners_hold_stays_blocked_if_delisted():
    subgraph = graph("T", [edge("A", "T", 60)])
    result = evaluate(subgraph, [designated("A"), designated("T")])
    assert result.reasons == ["DERIVED_50PCT", "DIRECT_DESIGNATION"]
    derived = next(f for f in result.findings if f.code == "DERIVED_50PCT")
    assert derived.pct == 60 and derived.edge_ids == [edge("A", "T", 60).id]

    # A stake that is only blocked because the target is does not count.
    circular = graph("T", [edge("T", "X", 60), edge("X", "T", 60)])
    assert evaluate(circular, [designated("T")]).reasons == ["DIRECT_DESIGNATION"]


def test_derivations_say_why_each_node_is_in_its_set():
    subgraph = graph("T", [edge("A", "X", 60), edge("X", "T", 51), edge("C", "T", 49)])
    result = evaluate(subgraph, [designated("A")])
    why = {item.node_id: item for item in result.derivations}
    assert (why["A"].basis, why["A"].round, len(why["A"].sanction_ids)) == ("SEED", 0, 1)
    assert (why["X"].basis, why["X"].round, why["X"].aggregate_pct) == ("AGGREGATE", 1, 60)
    assert (why["T"].round, why["T"].edge_ids) == (2, [edge("X", "T", 51).id])
    assert "C" not in why


# --- parallel and ultimate-parent edges -------------------------------------------------


def test_parallel_edges_are_one_holding():
    """A registry's direct and ultimate record of one pair: one hop, one path."""
    pair = [
        edge("A", "T", rel="CONSOLIDATED_BY"),
        edge("A", "T", rel="CONSOLIDATED_BY", ultimate=True),
    ]
    result = evaluate(graph("T", pair), [designated("A")])
    assert result.possibly_blocked_set == ["T"]
    assert [path.edge_ids for path in result.paths] == [[pair[0].id]]
    assert result.effective_exposure == EffectiveExposure(has_unknown=True)
    assert gaps_of(result) == {("NULL_PCT_EDGE", item.id, True) for item in pair}


def test_a_known_stake_does_not_cancel_a_consolidation_of_the_same_pair():
    stake, consolidation = edge("A", "T", 30), edge("A", "T", rel="CONSOLIDATED_BY")
    result = evaluate(graph("T", [stake, consolidation]), [designated("A")])
    assert result.recommendation == "REVIEW" and result.possibly_blocked_set == ["T"]
    assert result.aggregate_pct == 30
    assert result.effective_exposure == EffectiveExposure(max_pct=30, sum_pct=30)
    assert [path.edge_ids for path in result.paths] == [[stake.id]]
    assert gaps_of(result) == {("NULL_PCT_EDGE", consolidation.id, True)}


def test_an_ultimate_parent_shortcut_does_not_restate_the_direct_chain():
    shortcut = edge("A", "T", rel="CONSOLIDATED_BY", ultimate=True)
    subgraph = graph("T", [edge("A", "M", 30), edge("M", "T", 100), shortcut])
    result = evaluate(subgraph, [designated("A")])
    assert [path.node_ids for path in result.paths] == [["A", "M", "T"]]
    assert result.effective_exposure == EffectiveExposure(max_pct=30, sum_pct=30)
    # Consolidated by a blocked ultimate parent: possibly blocked, whatever the chain says.
    assert result.possibly_blocked_set == ["T"]
    assert gaps_of(result) == {("NULL_PCT_EDGE", shortcut.id, False)}

    alone = evaluate(graph("T", [shortcut]), [designated("A")])
    assert [path.edge_ids for path in alone.paths] == [[shortcut.id]]


def test_without_the_presumption_an_unknown_stake_is_still_a_gap():
    subgraph = graph("T", [edge("A", "T", rel="CONSOLIDATED_BY")])
    result = evaluate(subgraph, [designated("A")], presume_majority_for_consolidation=False)
    assert not result.possibly_blocked_set
    assert (result.recommendation, result.reasons) == ("REVIEW", ["DECISION_RELEVANT_GAP"])


# --- exposure ---------------------------------------------------------------------------


def test_exposure_counts_from_the_last_blocked_entity():
    """A holds 60 % of X, so X is blocked in full; X's 20 % is 20 %, not 20 % + 12 %."""
    subgraph = graph("T", [edge("A", "X", 60), edge("X", "T", 20)])
    result = evaluate(subgraph, [designated("A")])
    assert result.blocked_set == ["A", "X"]
    assert result.effective_exposure == EffectiveExposure(max_pct=20, sum_pct=20)
    assert result.recommendation == "CLEAR"
    assert [path.node_ids for path in result.paths] == [["A", "X", "T"]]


def test_a_level_is_compared_with_the_exact_value_not_the_rounded_one():
    # 49.9999 % of 50.0001 % is 24.99999999 %: below 25, though it rounds to 25.0000.
    subgraph = graph("T", [edge("A", "X", "49.9999"), edge("X", "T", "50.0001")])
    result = evaluate(subgraph, [designated("A")])
    assert result.recommendation == "CLEAR"
    assert result.effective_exposure.sum_pct == Decimal("24.9999")

    chain = [edge(f"N{i}", f"N{i + 1}", "33.3333") for i in range(5)] + [edge("N5", "T", 100)]
    deep = evaluate(graph("T", chain), [designated("N0")])
    assert deep.effective_exposure.sum_pct == Decimal("0.4115")


def test_exposure_is_not_computed_for_a_blocked_target_or_over_control_links():
    blocked = evaluate(graph("T", [edge("A", "T", 60)]), [designated("A")])
    assert blocked.effective_exposure == EffectiveExposure()
    control = evaluate(graph("T", [edge("A", "T", rel="CONTROLS")]), [designated("A")])
    assert control.effective_exposure == EffectiveExposure()


def test_paths_are_counted_and_only_a_cycle_is_enumerated_within_a_limit():
    """Step 23: an acyclic graph has no path limit; inside a cycle the simple paths
    are enumerated within `max_paths` times the configured steps per path."""
    diamond = [edge("A", "X", 30), edge("A", "Y", 30), edge("X", "T", 50), edge("Y", "T", 50)]
    result = evaluate(graph("T", diamond), [designated("A")], max_paths=1)
    assert (len(result.paths), result.paths_total) == (2, 2)
    assert result.effective_exposure.sum_pct == Decimal("30")

    cycle = [edge("A", "X", 30), edge("X", "Y", 30), edge("Y", "X", 30)]
    cycle += [edge("X", "T", 50), edge("Y", "T", 50)]
    subgraph = graph("T", cycle)
    # A→X→T and A→X→Y→T: inside the cycle, only simple paths.
    assert evaluate(subgraph, [designated("A")], max_paths=1).paths_total == 2
    config = engine_config()
    tight = config.model_copy(
        update={"query": config.query.model_copy(update={"component_steps_per_path": 1})}
    )
    pack = RulePack.model_validate({**PACK.model_dump(), "max_paths": 1})
    with pytest.raises(PathLimitExceeded, match="max_paths"):
        RuleEngine(pack, tight).evaluate(subgraph, [designated("A")])


def test_a_memo_shows_the_shortest_paths_and_counts_them_all():
    """`max_evidence_paths` per designation, fewest hops first, then by node ids."""
    layers = [edge("A", f"M{i}", 10) for i in range(3)]
    layers += [edge(f"M{i}", f"N{j}", 10) for i in range(3) for j in range(3)]
    layers += [edge(f"N{j}", "T", 10) for j in range(3)] + [edge("A", "T", 5)]
    result = evaluate(graph("T", layers), [designated("A")], max_evidence_paths=4)
    assert result.paths_total == 10
    assert [path.node_ids for path in result.paths] == [
        ["A", "M0", "N0", "T"],
        ["A", "M0", "N1", "T"],
        ["A", "M0", "N2", "T"],
        ["A", "T"],
    ]


# --- control links ----------------------------------------------------------------------


def test_a_control_link_counts_anywhere_upstream_and_a_target_pack_cites_the_route():
    control, stake = edge("D", "M", rel="CONTROLS"), edge("M", "T", 100)
    subgraph = graph("T", [control, stake])
    upstream = evaluate(subgraph, [designated("D")])
    assert (upstream.recommendation, upstream.reasons) == ("REVIEW", ["CONTROL_LINK"])
    finding = upstream.findings[0]
    assert (finding.subject_id, finding.edge_ids) == ("D", [control.id])

    # A route that crosses a control link is reviewed at either scope; a target
    # pack, which reads no link above the target alone, cites the whole route.
    target = evaluate(subgraph, [designated("D")], control_link_scope="target")
    assert (target.recommendation, target.reasons) == ("REVIEW", ["CONTROL_LINK"])
    assert target.findings[0].edge_ids == sorted([control.id, stake.id])
    assert evaluate(subgraph, [designated("D")], control_link_review=False).reasons == []
    direct = graph("T", [edge("D", "T", rel="CONTROLS")])
    assert evaluate(direct, [designated("D")], control_link_scope="target").reasons == [
        "CONTROL_LINK"
    ]


def test_a_chain_of_control_links_alone_is_reviewed_even_when_the_pack_says_target():
    chain = [edge("D", "M", rel="CONTROLS"), edge("M", "T", rel="CONTROLS")]
    result = evaluate(graph("T", chain), [designated("D")], control_link_scope="target")
    assert (result.recommendation, result.reasons) == ("REVIEW", ["CONTROL_LINK"])
    finding = result.findings[0]
    assert finding.subject_id == "D"
    assert finding.edge_ids == sorted(e.id for e in chain)
    # A link into the target is reported once, by the hop that makes it.
    both = [*chain, edge("D", "T", rel="CONTROLS")]
    assert evaluate(graph("T", both), [designated("D")], control_link_scope="target").reasons == [
        "CONTROL_LINK"
    ]
    assert evaluate(graph("T", chain), [designated("D")], control_link_review=False).reasons == []


def test_a_party_flagged_later_on_a_control_chain_never_clears_it():
    """RULES_VERSION 7: D controls M, which holds 10 % of the target. Designating M as
    well leaves the chain D's, since it crossed control before reaching M."""
    control, stake = edge("D", "M", rel="CONTROLS"), edge("M", "T", 10)
    subgraph = graph("T", [control, stake])
    for matches in ([designated("D")], [designated("D"), designated("M")]):
        result = evaluate(subgraph, matches, control_link_scope="target")
        assert (result.recommendation, result.reasons) == ("REVIEW", ["CONTROL_LINK"])
        assert [(f.subject_id, f.edge_ids) for f in result.findings] == [
            ("D", sorted([control.id, stake.id]))
        ]
    # A chain whose control link is past a flagged party is that party's alone.
    below = graph("T", [edge("D", "M", 10), edge("M", "N", rel="CONTROLS"), edge("N", "T", 10)])
    result = evaluate(below, [designated("D"), designated("M")], control_link_scope="target")
    assert [f.subject_id for f in result.findings if f.code == "CONTROL_LINK"] == ["M"]


@pytest.mark.parametrize("scope", ["upstream", "target"])
def test_an_owner_of_a_controller_is_reviewed(scope):
    """A blocked party owns 30 % of the target's controller: below the test, but a control link."""
    stake, control = edge("B", "X", 30), edge("X", "T", rel="CONTROLS")
    near = designated("B", by="L", confidence=0.95, jurisdictions_agree=False)
    for matches in ([near], [designated("B")]):
        result = evaluate(graph("T", [stake, control]), matches, control_link_scope=scope)
        assert result.recommendation == "REVIEW"
    confirmed = evaluate(graph("T", [stake, control]), [designated("B")], control_link_scope=scope)
    assert confirmed.reasons == ["CONTROL_LINK"]
    assert (confirmed.findings[0].subject_id, confirmed.findings[0].edge_ids) == (
        "B",
        sorted([stake.id, control.id]),
    )


def test_a_stronger_match_on_a_controller_never_clears_what_a_weaker_one_reviews():
    """The counterexample Hypothesis found: N2 was a review-band match, then 50 % blocked."""
    edges = [
        edge("N3", "N2", 50),
        edge("N2", "N5", rel="CONTROLS"),
        edge("N5", "N0", rel="CONTROLS"),
    ]
    subgraph = graph("N0", edges)
    near = designated("N2", by="L", confidence=0.95, jurisdictions_agree=False)
    weaker = evaluate(subgraph, [near], control_link_scope="target")
    stronger = evaluate(subgraph, [near, designated("N3")], control_link_scope="target")
    assert weaker.recommendation == "REVIEW"
    assert stronger.recommendation == "REVIEW"
    assert "N2" in stronger.blocked_set


# --- gaps -------------------------------------------------------------------------------


def test_a_gap_decides_only_on_a_path_from_a_blocked_party():
    edges = [edge("A", "X", 20), edge("X", "T", 100), edge("C", "T", rel="CONSOLIDATED_BY")]
    subgraph = graph(
        "T",
        edges,
        lei_statuses={"X": "RETIRED", "C": "LAPSED"},
        reporting_exceptions=[reporting_exception("C")],
        set_gaps=[over_100("C")],
    )
    clean = evaluate(subgraph)
    assert clean.recommendation == "CLEAR"
    assert {code for code, _, relevant in gaps_of(clean) if not relevant} == {
        "LAPSED_LEI",
        "NULL_PCT_EDGE",
        "PCT_SUM_OVER_100",
        "REPORTING_EXCEPTION",
    }

    result = evaluate(subgraph, [designated("A")])
    assert result.reasons == ["DECISION_RELEVANT_GAP"]
    assert {gap for gap in gaps_of(result) if gap[2]} == {("LAPSED_LEI", "X", True)}
    assert [finding.subject_id for finding in result.findings] == ["X"]

    every = evaluate(subgraph, gap_scope="any")
    assert every.recommendation == "REVIEW" and all(gap[2] for gap in gaps_of(every))


def test_a_truncated_traversal_always_decides():
    subgraph = graph("T", [edge("A", "T", 10)], truncated_at=["A"])
    result = evaluate(subgraph)
    assert gaps_of(result) == {("DEPTH_LIMIT_REACHED", "A", True)}
    assert result.reasons == ["DECISION_RELEVANT_GAP"]


def test_a_linked_record_with_owners_of_its_own_is_a_gap():
    subgraph = graph("T", [edge("A", "T", 100)], links=[link("T", "T2")])
    result = evaluate(subgraph)
    assert gaps_of(result) == {("POSSIBLE_DUPLICATE", "T", True)}
    assert result.recommendation == "REVIEW"

    assert evaluate(subgraph, duplicate_link_review=False).recommendation == "CLEAR"
    for quiet in (
        link("T", "T2", has_upstream=False),
        link("T", "T2", confidence=0.78),
        # The other record is in the graph, so its owners are too.
        link("T", "A"),
    ):
        same = graph("T", [edge("A", "T", 100)], links=[quiet])
        assert evaluate(same).recommendation == "CLEAR"


# --- the command ------------------------------------------------------------------------


def build_with_the_cli():
    for command in (["ingest", "--source", "fixtures"], ["normalize"], ["build-graph"]):
        assert runner.invoke(app, command).exit_code == 0


def test_eval_reports_every_suite():
    build_with_the_cli()
    result = runner.invoke(app, ["eval", "--suite", "all"])
    assert result.exit_code == 0, result.output
    assert "34/34 scenarios passed" in result.output
    assert "SCEN-23" in result.output and "pipeline suite" in result.output
    for metric in ("Decision accuracy", "Evidence-path recall", "ER precision@1"):
        assert metric in result.output
    assert "BELOW" not in result.output

    rules_only = runner.invoke(app, ["eval", "--suite", "rules", "--role", "auditor"])
    assert rules_only.exit_code == 0 and "ER precision@1" not in rules_only.output


def test_eval_runs_the_gold_scenarios_only_on_a_fixtures_set(con):
    """Real data is scored on real names; the gold scenarios describe the fixtures."""
    build_with_the_cli()
    con.execute("UPDATE snapshot_set_info SET family = 'real'")
    con.commit()
    real = con.execute("SELECT snapshot_set_id FROM snapshot_set_info").fetchone()[0]
    con.close()
    for suite in ("rules", "pipeline"):
        result = runner.invoke(app, ["eval", "--suite", suite, "--snapshot", real])
        assert result.exit_code == 2 and "family 'real'" in result.output, suite
    # Labelled names that are not there: say which file is missing.
    missing = ["--labels", "eval/none.csv"]
    result = runner.invoke(app, ["eval", "--suite", "er", "--snapshot", real, *missing])
    assert result.exit_code == 2 and "eval/none.csv" in result.output
    labelled = ["--labels", "eval/er_labelled.csv"]
    result = runner.invoke(app, ["eval", "--suite", "er", "--snapshot", real, *labelled])
    assert result.exit_code == 0 and "ER precision@1" in result.output


def test_eval_fails_when_a_scenario_does(tmp_path, monkeypatch):
    build_with_the_cli()
    strict = tmp_path / "rules"
    strict.mkdir()
    data = {**PACK.model_dump(mode="json"), "threshold_operator": ">"}
    (strict / "strict.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setattr(pack_module, "RULES_DIR", strict)

    result = runner.invoke(app, ["eval", "--suite", "rules", "--rule-pack", "strict"])
    assert result.exit_code == 1
    # Exactly 50 % no longer meets the test.
    assert "SCEN-07  FAIL  REVIEW" in result.output
    assert "recommendation: expected ESCALATE" in result.output
    assert "BELOW" in result.output


def test_eval_refuses_what_it_cannot_run():
    assert runner.invoke(app, ["eval"]).exit_code == 2  # no database
    assert runner.invoke(app, ["ingest", "--source", "fixtures"]).exit_code == 0
    unbuilt = runner.invoke(app, ["eval"])
    assert unbuilt.exit_code == 1 and "ubo build-graph" in unbuilt.output
    assert runner.invoke(app, ["eval", "--rule-pack", "nonesuch"]).exit_code == 2
    assert runner.invoke(app, ["eval", "--role", "analyst"]).exit_code == 1


# --- Step 16: stakes as intervals, and votes --------------------------------------------

F = Fraction


def iv(text):
    """`(25, 50]` -> a `Stake`."""
    opening, rest = text[0], text[1:-1]
    low, high = (F(part.strip()) for part in rest.split(","))
    return Stake(low, high, opening == "[", text[-1] == "]")


@pytest.mark.parametrize(
    ("stake", "operator", "every", "some"),
    [
        # At 50 under ">=": a closed end counts; under ">" an open low end does.
        ("[50, 50]", ">=", True, True),
        ("[50, 50]", ">", False, False),
        ("(50, 75)", ">=", True, True),
        ("(50, 75)", ">", True, True),
        ("[50, 75]", ">", False, True),
        ("(25, 50]", ">=", False, True),
        ("(25, 50]", ">", False, False),
        ("(25, 50)", ">=", False, False),
        ("[40, 60)", ">=", False, True),
        ("[40, 60)", ">", False, True),
        ("[75, 100]", ">", True, True),
        ("(0, 10)", ">=", False, False),
    ],
)
def test_every_value_and_some_value_of_an_interval_against_each_operator(
    stake, operator, every, some
):
    item = iv(stake)
    assert item.every_meets(operator, F(50)) is every
    assert item.some_meets(operator, F(50)) is some


@pytest.mark.parametrize(
    ("stakes", "total", "largest"),
    [
        (["[25, 25]", "[30, 30]"], "[55, 55]", "[30, 30]"),
        (["(25, 50]", "(25, 50]"], "(50, 100]", "(25, 50]"),
        (["[25, 50]", "(25, 50]"], "(50, 100]", "[25, 50]"),
        (["[25, 50)", "[10, 50]"], "[35, 100)", "[25, 50]"),
        (["(0, 10)", "[60, 60]"], "(60, 70)", "[60, 60]"),
        (["[40, 60)", "(40, 60]"], "(80, 120)", "[40, 60]"),
    ],
)
def test_intervals_add_end_by_end_and_the_largest_takes_each_end(stakes, total, largest):
    items = [iv(text) for text in stakes]
    assert stake_sum(items) == iv(total)
    assert stake_max(items) == iv(largest)


def test_a_chain_of_intervals_multiplies_end_by_end():
    assert stake_product([iv("[50, 50]"), iv("(40, 60]")]) == iv("(20, 30]")
    assert stake_product([iv("[50, 50]"), iv("[80, 80]")]) == Stake.point(F(40))


def test_a_point_behaves_as_the_one_figure_did():
    for value in (F(49), F(50), F(51)):
        point = Stake.point(value)
        for operator in (">=", ">"):
            meets = value > 50 if operator == ">" else value >= 50
            assert point.every_meets(operator, F(50)) is meets
            assert point.some_meets(operator, F(50)) is meets


def _packs():
    return {name: load_rule_pack(pack_path(name)) for name in ("ofac", "uk_ofsi", "eu")}


def test_a_stake_held_as_trustee_is_the_trustee_s_and_a_gap_on_a_path():
    """Step 21: counted as the trustee's holding (the cautious side), with a TRUST_HOLDING
    gap on the edge, decision-relevant on a path; a firm member's stake has no gap."""
    on_path = edge("A", "T", 60, basis="as_trustee")
    off_path = edge("C", "T", 30, basis="as_trustee")
    firm = edge("D", "T", 10, basis="as_firm_member")
    result = RuleEngine(_packs()["ofac"]).evaluate(
        graph("T", [on_path, off_path, firm]), [designated("A")]
    )
    assert (result.recommendation, result.blocked_set) == ("ESCALATE", ["A", "T"])
    gaps = {(gap.code, gap.subject_id): gap.decision_relevant for gap in result.data_gaps}
    assert gaps == {
        ("TRUST_HOLDING", on_path.id): True,
        ("TRUST_HOLDING", off_path.id): False,
    }
    # The same stake held outright blocks the same: only the gap differs.
    plain = RuleEngine(_packs()["ofac"]).evaluate(
        graph("T", [edge("A", "T", 60)]), [designated("A")]
    )
    assert (plain.recommendation, plain.blocked_set, plain.data_gaps) == (
        "ESCALATE",
        ["A", "T"],
        [],
    )


def test_a_range_alone_makes_its_holder_possibly_blocked_and_reports_its_ends():
    subgraph = graph("T", [edge("A", "T", stake=("(]", 25, 50))])
    result = RuleEngine(_packs()["ofac"]).evaluate(subgraph, [designated("A")])
    assert result.possibly_blocked_set == ["T"]
    (why,) = [d for d in result.derivations if d.node_id == "T"]
    assert (why.basis, str(why.aggregate_pct), str(why.aggregate_pct_high), why.pct_bounds) == (
        "RANGE",
        "25.0000",
        "50.0000",
        "(]",
    )
    (gap,) = result.data_gaps
    assert (gap.code, gap.decision_relevant) == ("PCT_RANGE", True)
    near = next(f for f in result.findings if f.code == "NEAR_MISS_AGGREGATE")
    assert (str(near.pct), str(near.pct_high), near.pct_bounds) == ("25.0000", "50.0000", "(]")
    assert (str(result.aggregate_pct), str(result.aggregate_pct_high)) == ("25.0000", "50.0000")
    exposure = result.effective_exposure
    assert (str(exposure.sum_pct), str(exposure.sum_pct_high)) == ("25.0000", "50.0000")
    assert result.stake_coverage.model_dump() == {"exact": 0, "range": 1, "none": 0}


def test_a_point_finding_dumps_as_it_did_before_ranges():
    result = RuleEngine(PACK).evaluate(graph("T", [edge("A", "T", 45)]), [designated("A")])
    near = next(f for f in result.findings if f.code == "NEAR_MISS_AGGREGATE")
    assert "pct_high" not in near.model_dump() and "pct_bounds" not in near.model_dump()
    assert "sum_pct_high" not in result.effective_exposure.model_dump()
    assert result.stake_coverage.model_dump() == {"exact": 1, "range": 0, "none": 0}


def own(node, pack):
    """A designation on the pack's own list."""
    return designated(node, list_source=pack.designation_lists[0])


def test_votes_are_a_second_test_never_added_to_shares():
    packs = _packs()
    # 30 % of the shares and 30 % of the votes: neither measure meets any test.
    split = graph("T", [edge("A", "T", 30), edge("A", "T", 30, interest="voting")])
    for name in ("uk_ofsi", "eu"):
        assert (
            "T" not in RuleEngine(packs[name]).evaluate(split, [own("A", packs[name])]).blocked_set
        )
    # A voting majority meets the UK and EU tests; under OFAC it is a control link.
    majority = graph("T", [edge("A", "T", 10), edge("A", "T", 60, interest="voting")])
    for name in ("uk_ofsi", "eu"):
        result = RuleEngine(packs[name]).evaluate(majority, [own("A", packs[name])])
        assert result.recommendation == "ESCALATE"
        (derived,) = [f for f in result.findings if f.code == "DERIVED_50PCT"]
        assert str(derived.pct) == "60.0000"
    ofac = RuleEngine(packs["ofac"]).evaluate(majority, [designated("A")])
    assert (ofac.recommendation, ofac.reasons) == ("REVIEW", ["CONTROL_LINK"])
    # A voting stake too small to meet OFAC's threshold is nothing to that pack.
    small = graph("T", [edge("A", "T", 10), edge("A", "T", 20, interest="voting")])
    assert RuleEngine(packs["ofac"]).evaluate(small, [designated("A")]).recommendation == "CLEAR"


# --- Step 20: packs that define regimes ------------------------------------------------

# A pack that tests the largest holding alone, as the UK pack does.
LARGEST = {"aggregate_blocked_owners": False, "threshold_operator": ">"}
REVIEW_SECTORAL = {"programs": [{"program": "*SECTORAL*", "treat": "review"}]}


def derivation(result, node_id):
    return next(why for why in result.derivations if why.node_id == node_id)


def test_the_first_program_rule_that_matches_wins_and_any_other_program_blocks():
    pack = RulePack.model_validate(
        {
            **PACK.model_dump(),
            "programs": [
                {"program": "EU-RUS-SECTORAL", "treat": "block"},
                {"program": "*SECTORAL*", "treat": "review"},
                {"program": "*TRAVEL*", "treat": "ignore"},
            ],
        }
    )
    assert pack.treatment("EU-RUS-SECTORAL") == "block"
    assert pack.treatment("UK-SECTORAL-2") == "review"
    assert pack.treatment("EU-TRAVEL-BAN") == "ignore"
    # Case-sensitive, and a program no rule names blocks.
    assert pack.treatment("eu-travel-ban") == "block"
    assert pack.treatment("US-IRAN") == "block"


def test_the_order_of_the_program_rules_is_part_of_the_pack():
    rules = [{"program": "*A*", "treat": "review"}, {"program": "*B*", "treat": "ignore"}]
    one = RulePack.model_validate({**PACK.model_dump(), "programs": rules})
    other = RulePack.model_validate({**PACK.model_dump(), "programs": rules[::-1]})
    assert one.treatment("AB") == "review" and other.treatment("AB") == "ignore"
    assert one.rule_pack_hash != other.rule_pack_hash


def test_a_reviewed_program_seeds_the_possibly_blocked_set_only():
    subgraph = graph("T", [edge("A", "T", 100)])
    result = evaluate(subgraph, [designated("A", program="FX-SECTORAL")], **REVIEW_SECTORAL)
    assert (result.recommendation, result.reasons) == ("REVIEW", ["POSSIBLY_BLOCKED"])
    assert result.possibly_blocked_set == ["A", "T"] and result.blocked_set == []
    seed = derivation(result, "A")
    assert (seed.block_set, seed.basis) == ("POSSIBLY_BLOCKED", "SEED")
    # A direct designation is no review-band match, whatever its program.
    assert gaps_of(result) == set()


def test_a_reviewed_program_in_the_review_band_is_still_a_review_band_match():
    subgraph = graph("T", [edge("A", "T", 100)])
    match = designated("A", by="Y", confidence=0.88, program="FX-SECTORAL")
    result = evaluate(subgraph, [match], **REVIEW_SECTORAL)
    assert result.possibly_blocked_set == ["A", "T"]
    assert gaps_of(result) == {("REVIEW_BAND_MATCH", "A", True)}


def test_a_match_on_a_blocking_and_a_reviewed_program_blocks_and_cites_the_blocking_one():
    reviewed = designated("A", program="FX-SECTORAL")
    record = reviewed.sanction_records[0]
    blocking = record.model_copy(update={"id": "blocking", "program": "P"})
    match = reviewed.model_copy(update={"sanction_records": [record, blocking]})
    result = evaluate(graph("T", [edge("A", "T", 100)]), [match], **REVIEW_SECTORAL)
    assert result.blocked_set == ["A", "T"]
    assert derivation(result, "A").sanction_ids == ["blocking"]


def test_an_ignored_program_never_decides_even_when_every_gap_does():
    subgraph = graph("T", [edge("A", "T", 100)])
    match = designated("A", program="FX-TRAVEL-BAN")
    ignore = {"programs": [{"program": "*TRAVEL*", "treat": "ignore"}], "gap_scope": "any"}
    result = evaluate(subgraph, [match], **ignore)
    assert result.recommendation == "CLEAR" and result.blocked_set == []
    assert gaps_of(result) == {("PROGRAM_NOT_APPLIED", "A", False)}
    (gap,) = result.data_gaps
    assert gap.provenance == match.sanction_records[0].provenance
    # A match too weak to count is not listed at all.
    weak = designated("A", by="Y", confidence=0.5, program="FX-TRAVEL-BAN")
    assert evaluate(subgraph, [weak], **ignore).data_gaps == []


def test_control_the_pack_blocks_on_puts_the_controlled_entity_in_the_set():
    board = {"control_blocks": ["board_appointment"]}
    control = edge("A", "M", rel="CONTROLS", basis="board_appointment")
    chain = graph("T", [control, edge("M", "T", 60)])
    result = evaluate(chain, [designated("A")], **board)
    assert (result.recommendation, result.reasons) == ("ESCALATE", ["DERIVED_50PCT"])
    why = derivation(result, "M")
    assert (why.block_set, why.basis, why.aggregate_pct) == ("BLOCKED", "CONTROL", None)
    assert why.edge_ids == [control.id]
    # Without the key it is a control link, as before Step 20.
    before = evaluate(chain, [designated("A")])
    assert (before.recommendation, before.reasons) == ("REVIEW", ["CONTROL_LINK"])
    # Influence is another kind of control: a link, never a block.
    influence = graph("T", [edge("A", "T", rel="CONTROLS", basis="significant_influence")])
    held = evaluate(influence, [designated("A")], **board)
    assert (held.recommendation, held.reasons) == ("REVIEW", ["CONTROL_LINK"])


def test_control_from_a_possibly_blocked_party_makes_a_possibly_blocked_one():
    subgraph = graph("T", [edge("A", "T", rel="CONTROLS", basis="board_appointment")])
    match = designated("A", by="Y", confidence=0.88)
    result = evaluate(subgraph, [match], control_blocks=["board_appointment"])
    assert result.possibly_blocked_set == ["A", "T"]
    assert derivation(result, "T").basis == "CONTROL"
    # Applied, so not also a control link for review.
    assert set(result.reasons) == {"DECISION_RELEVANT_GAP", "POSSIBLY_BLOCKED"}


def test_a_designated_target_also_held_by_blocking_control_states_both():
    subgraph = graph("T", [edge("B", "T", rel="CONTROLS", basis="board_appointment")])
    result = evaluate(
        subgraph, [designated("T"), designated("B")], control_blocks=["board_appointment"]
    )
    assert result.recommendation == "ESCALATE"
    assert result.reasons == ["CONTROL_LINK", "DIRECT_DESIGNATION"]
    (found,) = [f for f in result.findings if f.code == "CONTROL_LINK"]
    assert found.subject_id == "B"


def brothers(basis="family"):
    return graph(
        "T",
        [edge("A", "T", 30), edge("B", "T", 30), edge("A", "B", rel="RELATED_TO", basis=basis)],
    )


def test_related_holders_are_reviewed_together_when_owners_are_not_added():
    matches = [designated("A"), designated("B")]
    result = evaluate(brothers(), matches, **LARGEST)
    assert result.possibly_blocked_set == ["T"]
    why = derivation(result, "T")
    assert (why.basis, str(why.aggregate_pct)) == ("RELATED_AGGREGATE", "60.0000")
    related = next(e for e in brothers().edges if e.rel_type == "RELATED_TO")
    assert related.id in why.edge_ids and len(why.edge_ids) == 3
    # A basis the pack ignores joins no one.
    ignored = evaluate(
        brothers(),
        matches,
        **LARGEST,
        aggregate_related={"family": "ignore", "associate": "review"},
    )
    assert ignored.possibly_blocked_set == []
    # A pack that adds every owner's stake blocks, and needs no relation for it.
    added = evaluate(brothers(), matches)
    assert derivation(added, "T").basis == "AGGREGATE" and "T" in added.blocked_set


def test_related_holders_join_in_turn_and_must_together_meet_the_test():
    chained = graph(
        "T",
        [
            edge("A", "T", 20),
            edge("B", "T", 20),
            edge("C", "T", 20),
            edge("A", "B", rel="RELATED_TO"),
            edge("B", "C", rel="RELATED_TO", basis="associate"),
        ],
    )
    matches = [designated("A"), designated("B"), designated("C")]
    result = evaluate(chained, matches, **LARGEST)
    assert str(derivation(result, "T").aggregate_pct) == "60.0000"
    # Two of the three, 40 %, do not.
    pair = graph("T", [edge("A", "T", 20), edge("B", "T", 20), edge("A", "B", rel="RELATED_TO")])
    assert evaluate(pair, matches[:2], **LARGEST).possibly_blocked_set == []


def test_a_relation_is_never_a_hop():
    # The relative of the target's owner is designated, and holds nothing above it.
    beside = graph("T", [edge("O", "T", 100), edge("A", "O", rel="RELATED_TO")])
    assert "A" not in beside.depth_up
    result = evaluate(beside, [designated("A")])
    assert (result.recommendation, result.blocked_set, result.paths) == ("CLEAR", [], [])
    # A relation between a designated owner and the target is no control link either.
    near = graph("T", [edge("A", "T", 10), edge("A", "T", rel="RELATED_TO")])
    result = evaluate(near, [designated("A")])
    assert (result.recommendation, result.blocked_set) == ("CLEAR", ["A"])
    assert result.edges_checked == 1
