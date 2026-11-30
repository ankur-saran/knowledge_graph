"""The data-quality report, and the guard that keeps a shrunken feed off `real`."""

import json
import shutil

import pytest
from real_format import SAMPLES, restamp

from ubo_sentinel.pipeline.bronze import (
    ALIAS_LATEST,
    ALIAS_REAL,
    UnknownSnapshotSet,
    resolve_set,
)
from ubo_sentinel.pipeline.gold import build_gold
from ubo_sentinel.pipeline.loaders.real_loader import ingest_all
from ubo_sentinel.pipeline.quality import QualityError, check, quality_report
from ubo_sentinel.pipeline.transformer import build_silver

OS_PATH = "opensanctions/entities.ftm.json"


def build(con, ontology, path=SAMPLES):
    snapshot_set = ingest_all(con, path).snapshot_set
    build_silver(con, snapshot_set, ontology)
    build_gold(con, snapshot_set)
    return snapshot_set


def without(tmp_path, keep, name="refresh"):
    """A copy of the sample refresh whose list keeps only the records `keep` accepts."""
    refresh = shutil.copytree(SAMPLES, tmp_path / name)
    path = refresh / OS_PATH
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            kept.append(line)
            continue
        if keep(record):
            kept.append(line)
    path.write_text("".join(kept), encoding="utf-8", newline="")
    restamp(refresh)
    return refresh


def test_the_report_counts_what_the_sources_held(con, ontology):
    report = quality_report(con, build(con, ontology))
    assert {name: d["rows"] for name, d in report["datasets"].items()} == {
        # Companies House (Step 17): the company file and the PSC snapshot without
        # its summary line.
        "ch_companies": 10,
        "ch_psc": 17,
        "gleif_l1": 20,
        # The same records as gleif_l1 and os_entities, read for their addresses (Step 14).
        "gleif_l1_addresses": 20,
        "gleif_repex": 10,
        "gleif_rr": 13,
        # A relative of a designated person, and a family and an associate record (Step 20);
        # an aircraft and a security, and two holdings that name the vessel (Step 21).
        "os_addresses": 16,
        "os_entities": 19,
        "os_relationships": 12,
        "os_sanctions": 9,
    }
    assert report["family"] == "real"
    # The vessel's designation reaches it, now that it is an entity (Step 21).
    assert (report["designations"], report["active_designations"]) == (9, 8)
    # The target with no designation record, counted from Bronze.
    assert report["targets_without_designation"] == 1
    # Orvasko LLC and its OFAC record join by LEI; Sarvanta and Mirovane by name.
    joined = report["list_companies_joined"]
    assert (joined["LEI"], joined["FUZZY_NAME"]) == (2, 2)
    # And three PSCs to list records of their names (Sarvanta twice, Lomanov).
    assert report["links_by_match_type"] == {"FUZZY_NAME": 5}
    assert sum(report["name_link_scores"].values()) == 5
    assert report["filtered"]["os_entities"] == {"UNSUPPORTED_SCHEMA": 1}
    assert report["unreadable"]["pct"] == 1
    assert "changes" not in report
    # What a pack's `programs` must match, and no record on two lists (Step 20).
    assert report["programs_by_list"]["us_ofac_sdn"] == ["US-FXR-EO1", "US-FXR-EO2"]
    assert report["designations_on_several_lists"] == 0


def test_the_report_counts_stakes_by_source_and_psc_statements(con, ontology):
    report = quality_report(con, build(con, ontology))
    # Companies House states every stake as a band; OpenSanctions as a figure, a range or not.
    assert report["stake_coverage"]["companies_house"] == {"point": 0, "range": 9, "none": 0}
    # With a holding of the vessel and the owners the vessel and the aircraft state (Step 21).
    assert report["stake_coverage"]["opensanctions"] == {"point": 4, "range": 1, "none": 4}
    # Statements in force by kind, the super-secure PSC with them; a ceased one is not.
    assert report["psc_statements"] == {
        "no-individual-or-entity-with-signficant-control": 1,
        "psc-details-not-confirmed": 1,
        "psc-exists-but-not-identified": 1,
        "steps-to-find-psc-not-yet-completed": 1,
        "super-secure-person-with-significant-control": 1,
    }
    # A stake held as trustee has its own basis (Step 21); a control right so held is noted.
    assert report["noted"] == {"ch_psc": {"TRUST_OR_FIRM_CONTROL": 1}}
    # Only the ceased statement: a ceased PSC is kept with its period (Step 22).
    assert report["filtered"]["ch_psc"] == {
        "CEASED": 1,
        "NO_ENDS": 1,
        "NO_REGISTRABLE_PERSON": 1,
        "UNSUPPORTED_NATURE": 1,
    }


def test_a_set_that_lost_a_dataset_is_refused_until_accepted(con, ontology, tmp_path):
    first = build(con, ontology)
    assert check(con, first).accepted
    # A refresh without Companies House: its datasets are optional, so the set is made.
    refresh = shutil.copytree(SAMPLES, tmp_path / "no-ch")
    manifest = json.loads((refresh / "manifest.json").read_text(encoding="utf-8"))
    for key in ("ch_companies", "ch_psc"):
        del manifest["files"][key]
    (refresh / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    later = build(con, ontology, refresh)
    assert not {"ch_companies", "ch_psc"} & set(later.snapshot_ids)

    refused = check(con, later)
    # The datasets fell to zero; in the small sample, the entities fell with them.
    assert refused.shrunk == ["entities", "dataset:ch_companies", "dataset:ch_psc"]
    assert not refused.accepted
    assert resolve_set(con, ALIAS_REAL).snapshot_set_id == first.snapshot_set_id
    accepted = check(con, later, accept_shrink=True, reason="Companies House is withdrawn")
    assert accepted.accepted
    assert resolve_set(con, ALIAS_REAL).snapshot_set_id == later.snapshot_set_id


def test_a_refused_record_is_in_the_report(con, ontology, tmp_path, monkeypatch):
    monkeypatch.setenv("UBO_REJECT_LIMIT", "0.2")
    refresh = shutil.copytree(SAMPLES, tmp_path / "refresh")
    with (refresh / OS_PATH).open("a", encoding="utf-8", newline="") as f:
        f.write("not json\n")
    restamp(refresh)
    report = quality_report(con, build(con, ontology, refresh))
    assert report["datasets"]["os_entities"]["rejects"] == {"UNREADABLE": 1}


def test_a_first_set_is_accepted_and_becomes_real(con, ontology):
    with pytest.raises(UnknownSnapshotSet):
        resolve_set(con, ALIAS_REAL)
    snapshot_set = build(con, ontology)
    # Ingested and built, but not checked: not real yet.
    with pytest.raises(UnknownSnapshotSet):
        resolve_set(con, ALIAS_REAL)
    result = check(con, snapshot_set)
    assert (result.accepted, result.shrunk, result.compared_with) == (True, [], None)
    assert resolve_set(con, ALIAS_REAL).snapshot_set_id == snapshot_set.snapshot_set_id


def test_a_set_whose_designations_fell_is_refused_until_accepted(con, ontology, tmp_path):
    first = build(con, ontology)
    check(con, first)
    # A truncated list: most designation records are gone.
    refresh = without(tmp_path, lambda r: r["schema"] != "Sanction" or "orv" in r["id"])
    later = build(con, ontology, refresh)

    refused = check(con, later)
    assert refused.compared_with == first.snapshot_set_id
    assert refused.shrunk == ["active_designations"] and not refused.accepted
    change = refused.report["changes"]["active_designations"]
    assert change["previous"] == 8 and change["current"] < 8 and change["change"] < -0.2
    # `latest` moved; `real` did not.
    assert resolve_set(con, ALIAS_LATEST).snapshot_set_id == later.snapshot_set_id
    assert resolve_set(con, ALIAS_REAL).snapshot_set_id == first.snapshot_set_id

    with pytest.raises(QualityError, match="needs a reason"):
        check(con, later, accept_shrink=True, reason=" ")
    accepted = check(con, later, accept_shrink=True, reason="OFAC delisted a programme")
    assert accepted.accepted and accepted.reason == "OFAC delisted a programme"
    assert resolve_set(con, ALIAS_REAL).snapshot_set_id == later.snapshot_set_id


def test_a_small_fall_is_accepted(con, ontology, tmp_path):
    check(con, build(con, ontology))
    refresh = without(tmp_path, lambda r: r["id"] != "os-fx-teverin-uk")
    result = check(con, build(con, ontology, refresh))
    assert result.accepted and result.shrunk == []
    assert result.report["changes"]["rows.os_sanctions"]["change"] == pytest.approx(
        -1 / 9, abs=1e-4
    )


def test_the_shrink_limit_can_be_set(con, ontology, tmp_path, monkeypatch):
    check(con, build(con, ontology))
    refresh = without(tmp_path, lambda r: r["id"] != "os-fx-teverin-uk")
    monkeypatch.setenv("UBO_SHRINK_LIMIT", "0.01")
    later = build(con, ontology, refresh)
    # Teverin's designation had ended: neither guarded count moved.
    assert check(con, later).accepted
    refresh = without(tmp_path, lambda r: r["id"] != "os-fx-orv-sdn", name="again")
    assert check(con, build(con, ontology, refresh)).shrunk == ["active_designations"]


def test_an_unbuilt_set_cannot_be_checked(con):
    snapshot_set = ingest_all(con, SAMPLES).snapshot_set
    with pytest.raises(QualityError, match="no Silver build"):
        check(con, snapshot_set)
