"""Screening as of a date (Step 22): periods kept, not filtered, and read on a request's date."""

from datetime import UTC, date, datetime

import pytest
from conftest import PACK, T0
from e2e import cli, decision_id_of

from ubo_sentinel.agents import change_monitor as cm
from ubo_sentinel.agents.base import AS_OF_AFTER_SET, AsOfAfterSet, ScreenRequest
from ubo_sentinel.agents.explainer import render_memo
from ubo_sentinel.agents.supervisor import Recommended, Supervisor
from ubo_sentinel.audit.log import AuditLog
from ubo_sentinel.graph import queries
from ubo_sentinel.graph.store import GraphStore
from ubo_sentinel.models.change import Change
from ubo_sentinel.models.fixture_rows import RelationshipRow, SanctionRow, read_rows
from ubo_sentinel.models.memo import Memo
from ubo_sentinel.models.relationship import (
    Relationship,
    ended_relationship_id,
    in_force,
    relationship_id,
)
from ubo_sentinel.pipeline import silver
from ubo_sentinel.pipeline.bronze import resolve_set
from ubo_sentinel.pipeline.differ import diff_sets
from ubo_sentinel.pipeline.gold import build_gold
from ubo_sentinel.pipeline.loaders.fixture_loader import ingest_fixtures
from ubo_sentinel.pipeline.transformer import build_silver
from ubo_sentinel.rules.engine import RuleEngine
from ubo_sentinel.rules.evaluator import screen

AT = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
PAYMENT = date(2025, 6, 30)

# SCEN-34: a designation lifted on 2024-11-30 and imposed again on 2025-09-01.
S34_TARGET, S34_OWNER = "lei:FXS34TARGET000000000", "fx_list:s34-owner"
# SCEN-35: a designated seller's 60 % sold to a buyer on 2025-04-01.
S35_TARGET, S35_SELLER = "lei:FXS35TARGET000000000", "fx_list:s35-seller"
S35_BUYER = "lei:FXS35BUYER0000000000"
# SCEN-32: a vessel owned through two edges, from a source that states no period.
S32_VESSEL = "fx_registry:s32-vessel"


def now():
    return AT


def rules(store, target_id, as_of=None):
    return screen(store, RuleEngine(PACK), target_id, as_of=as_of)


# --- the period ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("on", "start", "end", "current", "expected"),
    [
        # From the start, and no longer on the end date.
        (date(2025, 1, 1), date(2025, 1, 1), None, True, True),
        (date(2024, 12, 31), date(2025, 1, 1), None, True, False),
        (date(2025, 3, 31), None, date(2025, 4, 1), False, True),
        (date(2025, 4, 1), None, date(2025, 4, 1), False, False),
        # No end stated: open for a record in force on its own as_of; for an ended one,
        # in force on any day before that as_of, the cautious side.
        (date(2030, 1, 1), None, None, True, True),
        (date(2026, 8, 31), None, None, False, True),
        (date(2026, 9, 1), None, None, False, False),
    ],
)
def test_a_period_holds_from_its_start_to_the_day_before_its_end(on, start, end, current, expected):
    assert in_force(on, start, end, current, record_as_of=date(2026, 9, 1)) is expected


def test_an_edge_without_a_period_is_written_as_before():
    edge = {
        "id": "e",
        "subject_id": "a",
        "object_id": "b",
        "rel_type": "OWNS",
        "basis": "shareholding",
        "provenance": {
            "source": "s",
            "source_record_id": "r",
            "snapshot_id": "x",
            "as_of": "2026-09-01",
            "confidence": 1.0,
        },
    }
    plain = Relationship.model_validate(edge)
    assert "valid_from" not in plain.model_dump() and not plain.has_period
    dated = Relationship.model_validate(edge | {"valid_from": "2020-01-01"})
    assert dated.model_dump(mode="json")["valid_from"] == "2020-01-01" and dated.has_period
    with pytest.raises(ValueError, match="valid_to"):
        Relationship.model_validate(edge | {"valid_from": "2020-01-01", "valid_to": "2019-01-01"})


def test_an_ended_edge_has_its_own_id_and_an_edge_in_force_keeps_its_id():
    current = relationship_id("a", "b", "OWNS", False, "equity")
    ended = ended_relationship_id("a", "b", "OWNS", False, "equity", "2018-03-01", "2025-04-01")
    again = ended_relationship_id("a", "b", "OWNS", False, "equity", "2025-06-01", None)
    assert len({current, ended, again}) == 3


def test_the_fixture_files_state_periods_in_optional_columns():
    # A file may leave out each optional group whole (the range, the period).
    assert ["valid_from", "valid_to"] == RelationshipRow.headers()[0][-2:]
    assert len(RelationshipRow.headers()) == 4
    rows = {row.source_record_id: row for row in read_rows(T0 / "sanctions.csv", SanctionRow)}
    lifted = rows["s34-des-1"]
    assert (lifted.start_date, lifted.end_date, lifted.is_active) == (
        date(2021, 5, 10),
        date(2024, 11, 30),
        False,
    )
    with pytest.raises(ValueError, match="is_active"):
        SanctionRow.model_validate(lifted.model_dump() | {"is_active": True})


# --- Silver and Gold --------------------------------------------------------------------


def test_an_ended_stake_is_kept_apart_with_its_period(con, graph_t0):
    current = {(e.subject_id, e.object_id): e for e in silver.read_relationships(con, graph_t0)}
    (ended,) = silver.read_relationships(con, graph_t0, ended=True)
    assert (ended.subject_id, ended.object_id) == (S35_SELLER, S35_TARGET)
    assert (ended.valid_from, ended.valid_to) == (date(2018, 3, 1), date(2025, 4, 1))
    assert ended.id == ended_relationship_id(
        S35_SELLER, S35_TARGET, "OWNS", False, "equity", "2018-03-01", "2025-04-01"
    )
    assert (S35_SELLER, S35_TARGET) not in current
    bought = current[S35_BUYER, S35_TARGET]
    assert (bought.valid_from, bought.valid_to) == (date(2025, 4, 1), None)
    assert bought.id == relationship_id(S35_BUYER, S35_TARGET, "OWNS", False)

    # No walker of `graph_edges` sees the ended stake; it is in a table of its own,
    # and the seller has no owned entity in the degrees.
    tables = {
        table: {
            row[0]
            for row in con.execute(
                f"SELECT id FROM {table} WHERE snapshot_set_id = ?", [graph_t0]
            ).fetchall()
        }
        for table in ("graph_edges", "graph_edges_ended")
    }
    assert tables["graph_edges_ended"] == {ended.id}
    assert ended.id not in tables["graph_edges"]
    down = con.execute(
        "SELECT down_degree FROM graph_nodes WHERE snapshot_set_id = ? AND id = ?",
        [graph_t0, S35_SELLER],
    ).fetchone()[0]
    assert down == 0

    # Designations keep their periods; the lifted one is not active on its as_of.
    designations = {
        s.provenance.source_record_id: s
        for s in silver.read_sanctions(con, graph_t0)
        if s.entity_id == S34_OWNER
    }
    assert designations["s34-des-1"].end_date == date(2024, 11, 30)
    assert not designations["s34-des-1"].is_active
    assert designations["s34-des-2"].start_date == date(2025, 9, 1)


# --- what an as-of screen reads ----------------------------------------------------------


def test_a_subgraph_as_of_a_date_reads_the_edges_in_force_on_it(con, graph_t0):
    with GraphStore.open(graph_t0, con) as store:
        today = queries.get_ownership_subgraph(store, S35_TARGET, 5, 1)
        before = queries.get_ownership_subgraph(store, S35_TARGET, 5, 1, as_of=date(2025, 1, 15))
        paid = queries.get_ownership_subgraph(store, S35_TARGET, 5, 1, as_of=PAYMENT)
        long_ago = queries.get_ownership_subgraph(store, S35_TARGET, 5, 1, as_of=date(2017, 1, 1))
    assert set(today.depth_up) == set(paid.depth_up) == {S35_TARGET, S35_BUYER}
    assert set(before.depth_up) == {S35_TARGET, S35_SELLER}
    assert set(long_ago.depth_up) == {S35_TARGET}
    assert (today.as_of, paid.as_of) == (None, PAYMENT)
    assert "as_of" not in today.model_dump()


def test_a_designation_lifted_and_imposed_again(con, graph_t0):
    with GraphStore.open(graph_t0, con) as store:
        outcomes = {
            on: rules(store, S34_TARGET, on).recommendation
            for on in (None, date(2022, 1, 1), PAYMENT, date(2025, 9, 1))
        }
        lifted = queries.get_sanctioned_nodes(
            store, queries.get_ownership_subgraph(store, S34_TARGET, 5, 1, as_of=PAYMENT)
        )
    assert outcomes == {
        None: "ESCALATE",
        date(2022, 1, 1): "ESCALATE",
        PAYMENT: "CLEAR",
        date(2025, 9, 1): "ESCALATE",
    }
    # On the payment date the match is still shown, with neither record in force.
    (match,) = lifted
    assert match.entity_id == S34_OWNER and not match.is_active
    assert not any(record.is_active for record in match.sanction_records)


def test_a_stake_sold_before_the_payment_date(con, graph_t0):
    with GraphStore.open(graph_t0, con) as store:
        paid = rules(store, S35_TARGET, PAYMENT)
        before = rules(store, S35_TARGET, date(2025, 3, 31))
        today = rules(store, S35_TARGET)
    assert (paid.recommendation, paid.data_gaps) == ("CLEAR", [])
    assert today.recommendation == "CLEAR"
    assert before.recommendation == "ESCALATE"
    assert set(before.blocked_set) == {S35_SELLER, S35_TARGET}


def test_an_as_of_screen_states_what_it_could_not_know(con, graph_t0):
    with GraphStore.open(graph_t0, con) as store:
        today = rules(store, S32_VESSEL)
        dated = rules(store, S32_VESSEL, date(2026, 1, 1))
        dated_34 = rules(store, S34_TARGET, date(2026, 1, 1))
    assert not [gap for gap in today.data_gaps if gap.code == "HISTORY_UNKNOWN"]
    unknown = [gap for gap in dated.data_gaps if gap.code == "HISTORY_UNKNOWN"]
    # Both edges of the path and the designation on its start state no period.
    subjects = {gap.subject_id for gap in unknown}
    assert "fx_list:s32-listed" in subjects and len(subjects) == 3
    assert all(gap.decision_relevant for gap in unknown)
    # The recommendation is not lowered: the vessel is still blocked, which decides.
    assert dated.recommendation == today.recommendation == "ESCALATE"
    # SCEN-34's rows state every period.
    assert not [gap for gap in dated_34.data_gaps if gap.code == "HISTORY_UNKNOWN"]


# --- the request and the decision ----------------------------------------------------------


def test_as_of_is_part_of_the_decision_and_its_id(fresh_con, ontology):
    con, _ = fresh_con()
    supervisor = Supervisor(ontology, AuditLog(), now=now)
    request = ScreenRequest(target_id=S34_TARGET)
    today = supervisor.run(request, con)
    paid = supervisor.run(request.model_copy(update={"as_of": PAYMENT}), con)
    assert isinstance(today, Recommended) and isinstance(paid, Recommended)
    assert (today.decision.recommendation, paid.decision.recommendation) == ("ESCALATE", "CLEAR")
    assert today.decision.decision_id != paid.decision.decision_id
    assert "as_of" not in today.decision.canonical_payload()
    assert paid.decision.canonical_payload()["as_of"] == "2025-06-30"
    assert "as_of" not in request.model_dump(mode="json")
    memo = Memo.model_validate(paid.decision.memo_json)
    assert memo.as_of == PAYMENT and paid.decision.guardrail_warnings == []
    assert "Screened as of 2025-06-30" in render_memo(memo)
    assert "as_of" not in today.decision.memo_json
    # Screening it again returns the decision on record.
    again = supervisor.run(request.model_copy(update={"as_of": PAYMENT}), con)
    assert not again.is_new and again.decision == paid.decision


def test_a_date_after_the_set_is_refused(fresh_con, ontology):
    con, _ = fresh_con()
    supervisor = Supervisor(ontology, AuditLog(), now=now)
    # The newest as_of of the t0 snapshots is the list's, 2026-09-15.
    supervisor.run(ScreenRequest(target_id=S34_TARGET, as_of=date(2026, 9, 15)), con)
    with pytest.raises(AsOfAfterSet, match=AS_OF_AFTER_SET):
        supervisor.run(ScreenRequest(target_id=S34_TARGET, as_of=date(2026, 9, 16)), con)
    assert not [r for r in AuditLog().records() if r["event_type"] == "SCREEN_FAILED"]


def test_the_screen_command_takes_as_of(fresh_db):
    fresh_db()
    dated = cli("screen", "Quillmere Dye Works Ltd", "--as-of", "2025-06-30")
    assert dated.exit_code == 0, dated.output
    assert "CLEAR" in dated.output and "As of: 2025-06-30" in dated.output
    today = cli("screen", "Quillmere Dye Works Ltd")
    assert "ESCALATE" in today.output and "As of" not in today.output
    assert decision_id_of(dated.output) != decision_id_of(today.output)
    refused = cli("screen", "Quillmere Dye Works Ltd", "--as-of", "2027-01-01")
    assert refused.exit_code == 2 and AS_OF_AFTER_SET in refused.output
    assert cli("screen", "Quillmere Dye Works Ltd", "--as-of", "June").exit_code == 2


# --- the monitor --------------------------------------------------------------------------


def _change(start, end, before=True):
    side = {"valid_from": start, "valid_to": end}
    return Change(
        change_id="c",
        domain="edge",
        kind="REMOVED" if before else "ADDED",
        cause="OWNERSHIP",
        key="k",
        anchor_ids=["a"],
        before=side if before else None,
        after=None if before else side,
    )


def test_a_change_covers_a_date_its_period_holds():
    assert cm.covers(_change("2019-02-01", None), PAYMENT)
    assert not cm.covers(_change("2019-02-01", "2025-03-01", before=False), PAYMENT)
    assert cm.covers(_change(None, "2025-07-01"), PAYMENT)
    assert not cm.covers(_change("2025-07-01", None), PAYMENT)
    entity = Change(
        change_id="c", domain="entity", kind="CHANGED", cause="ENTITY", key="k", anchor_ids=[]
    )
    assert cm.covers(entity, PAYMENT)


def _late_filing(con, ontology, tmp_path):
    """A newer set in which SCEN-34's stake is filed late as sold on 2025-03-01."""
    folder = tmp_path / "late"
    folder.mkdir()
    text = (T0 / "relationships.csv").read_bytes().decode("utf-8")
    old = "fx_registry:s34-target,OWNS,70,shareholding,false,2019-02-01,"
    assert old in text
    folder.joinpath("relationships.csv").write_bytes(
        text.replace(old, old + "2025-03-01").encode("utf-8")
    )
    snapshot_set = ingest_fixtures(con, folder, base="fixtures").snapshot_set
    build_silver(con, snapshot_set, ontology)
    build_gold(con, snapshot_set)
    return snapshot_set.snapshot_set_id


def test_a_late_filing_queues_the_screens_whose_date_it_covers(fresh_con, ontology, tmp_path):
    con, (t0,) = fresh_con()
    supervisor = Supervisor(ontology, AuditLog(), now=now)
    decisions = {}
    for on in (PAYMENT, date(2018, 6, 1), None):
        outcome = supervisor.run(ScreenRequest(target_id=S34_TARGET, as_of=on), con)
        decisions[outcome.decision.decision_id] = on
    late = _late_filing(con, ontology, tmp_path)

    diff = diff_sets(con, t0, late)
    edges = {c.change_id: c for c in diff.changes if c.domain == "edge"}
    # The stake in force is gone, and an ended one with the filed period is there.
    assert {(c.kind, (c.after or c.before)["valid_to"]) for c in edges.values()} == {
        ("REMOVED", None),
        ("ADDED", "2025-03-01"),
    }
    # The target has no owner today: an entity change, which states no period.
    (entity,) = [c for c in diff.changes if c.domain == "entity"]
    assert entity.fields == ["has_upstream"]
    # The target's history reads the period as it was filed.
    with GraphStore.open(late, con) as store:
        (step,) = queries.get_entity_history(store, S34_TARGET)
    assert {c.change_id for c in step.changes} == {*edges, entity.change_id}

    run, _, _ = cm.build_queue(AuditLog(), con, resolve_set(con, late))
    hits = {decisions[item.prior_decision_id]: set(item.change_ids) for item in run.items}
    # The stake was held on the payment date and is held today: the edge changes
    # cover both. It was not yet held in mid-2018: only the entity change, which
    # has no period and so counts for every date, the cautious side, queues it.
    assert hits[PAYMENT] & set(edges) and hits[None] & set(edges)
    assert hits[date(2018, 6, 1)] == {entity.change_id}
    (dated,) = [item for item in run.items if item.as_of == PAYMENT]
    assert "as_of" not in next(i for i in run.items if i.as_of is None).model_dump()

    # The re-screen reads the same date, and on the late filing the owner held no
    # stake on it: nothing blocks the target.
    requests = {
        r["decision_id"]: r["payload"]["request"]
        for r in AuditLog().records()
        if r["event_type"] == "RECOMMENDED"
    }
    results = cm.rescreen(
        run.model_copy(update={"items": [dated]}),
        supervisor,
        con,
        actor="analyst",
        role="analyst",
        requests=requests,
    )
    (result,) = results
    assert result.decision.as_of == PAYMENT and result.decision.recommendation == "CLEAR"
