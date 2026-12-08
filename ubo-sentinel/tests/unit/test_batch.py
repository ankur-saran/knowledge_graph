"""Batch screening (Step 24): one ordinary screen per row, one record of the batch."""

import csv
import json
from pathlib import Path

import pytest
from e2e import cli, person_pii, screen_gold

from ubo_sentinel.agents import batch
from ubo_sentinel.agents import supervisor as supervisor_module
from ubo_sentinel.agents.supervisor import Supervisor
from ubo_sentinel.audit.log import AuditLog, var_dir
from ubo_sentinel.graph.views import pseudonym_for
from ubo_sentinel.present import RenderWithheld

SAMPLE = Path("eval/batch_sample.csv")
HEADER = "query,lei,registration_number,jurisdiction,target_id,rule_pack\n"


def write(tmp_path, text, name="batch.csv"):
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8"))
    return path


def batch_json(*args):
    result = cli("screen-batch", "--json", *args)
    return result, json.loads(result.output[result.output.index("{") :])


# --- reading the file ---------------------------------------------------------------------


def test_a_batch_file_is_read_row_by_row_with_empty_cells_as_none():
    rows = batch.read_batch(("﻿" + HEADER + "Acme Trading FZE,, ,,,\n,LEI1,,GB,,eu\n").encode())
    assert rows == [
        batch.BatchRow(number=1, query="Acme Trading FZE"),
        batch.BatchRow(number=2, lei="LEI1", jurisdiction="GB", rule_pack="eu"),
    ]
    # Any of the columns will do, in any order.
    assert batch.read_batch(b"target_id\nlei:X\n") == [batch.BatchRow(number=1, target_id="lei:X")]


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"", "needs a header"),
        (b"query,colour\nAcme,red\n", "Unknown column(s) colour"),
        (b"jurisdiction,rule_pack\nGB,ofac\n", "needs one of the columns"),
        (HEADER.encode(), "no rows"),
        (b"query\nAcme,extra\n", "more cells than the header"),
        ("query\nAcmé\n".encode("latin-1"), "not UTF-8"),
    ],
)
def test_a_file_that_is_not_a_batch_is_refused(data, message):
    with pytest.raises(batch.BatchError, match=message.replace("(", r"\(").replace(")", r"\)")):
        batch.read_batch(data)


def test_the_batch_id_is_over_the_file_the_set_and_the_pack():
    ids = {
        batch.batch_id("a" * 64, "set1", "ofac"),
        batch.batch_id("b" * 64, "set1", "ofac"),
        batch.batch_id("a" * 64, "set2", "ofac"),
        batch.batch_id("a" * 64, "set1", "eu"),
    }
    assert len(ids) == 4 and batch.batch_id("a" * 64, "set1", "ofac") in ids


# --- the command ----------------------------------------------------------------------------


def test_the_sample_gives_one_decision_or_disambiguation_per_row_and_records_once(
    fresh_db, ontology, gold
):
    (t0,) = fresh_db("t0")
    result = cli("screen-batch", "--file", SAMPLE, "--role", "analyst", "--actor", "A")
    # Silverline Commodities Ltd has two candidates: a pick is needed.
    assert result.exit_code == 3, result.output
    assert "Summary: 7 screened (7 recorded, 0 already on record), 1 need a pick" in result.output
    assert "Batch recorded." in result.output and "Audit head: " in result.output

    log = AuditLog()
    records = log.records()
    assert [r["event_type"] for r in records] == ["RECOMMENDED"] * 7 + ["BATCH_RUN"]
    run = batch.BatchRun.model_validate(records[-1]["payload"]["batch"])
    assert records[-1]["decision_id"] == f"batch:{run.batch_id}"
    assert (run.snapshot_set_id, run.rule_pack) == (t0, "ofac")
    assert [row.status for row in run.rows] == ["SCREENED"] * 3 + ["NEEDS_PICK"] + ["SCREENED"] * 4
    assert "lei:FXS16TARGET000000000" in run.rows[3].candidates
    assert run.rows[6].rule_pack == "uk_ofsi"
    assert run.rows[7].target_id is None  # nothing found: a decision all the same

    # Each decision is the one `ubo screen` makes: the same id.
    by_id = {s.id: s for s in gold}
    supervisor = Supervisor(ontology)
    for row, scenario in ((0, "SCEN-01"), (1, "SCEN-03"), (2, "SCEN-02"), (4, "SCEN-16")):
        expected = screen_gold(supervisor, by_id[scenario], "fixtures").decision.decision_id
        assert run.rows[row].decision_id == expected, scenario

    # Again: nothing is appended, and the run says so.
    again = cli("screen-batch", "--file", SAMPLE, "--role", "analyst", "--actor", "A")
    assert again.exit_code == 3, again.output
    assert "0 recorded, 7 already on record" in again.output
    assert "Batch already on record, unchanged." in again.output
    assert len(AuditLog().records()) == len(records)
    assert AuditLog().verify(ontology).intact

    # The results, as files.
    folder = var_dir() / "batch" / run.batch_id
    with (folder / "results.csv").open(encoding="utf-8", newline="") as f:
        shown = list(csv.DictReader(f))
    assert [row["row"] for row in shown] == [str(n) for n in range(1, 9)]
    assert tuple(shown[0]) == batch.RESULT_COLUMNS
    assert shown[0]["decision_id"] == run.rows[0].decision_id and shown[0]["recorded"]
    body = json.loads((folder / "results.json").read_text(encoding="utf-8"))
    assert body["counts"] == {"SCREENED": 7, "NEEDS_PICK": 1, "FAILED": 0, "REFUSED": 0}


def test_all_rows_screened_exits_0_and_json_names_the_results(fresh_db, tmp_path):
    fresh_db("t0")
    path = write(tmp_path, "query\nAcme Trading FZE\nVostrek Maritime LLC\n")
    result, body = batch_json("--file", path, "--role", "reviewer", "--actor", "R")
    assert result.exit_code == 0, result.output
    assert body["recorded"] and body["counts"]["SCREENED"] == 2
    assert Path(body["results"]).name == body["batch_id"]
    assert [row["recorded"] for row in body["rows"]] == ["new", "new"]


def test_a_failed_row_is_a_screen_failed_event_and_the_batch_goes_on(
    fresh_db, tmp_path, monkeypatch
):
    fresh_db("t0")
    real = supervisor_module.TraversalAgent.run

    def broken(self, state, ctx):
        if state.target_id == "lei:FXS03TARGET000000000":
            raise ValueError("cannot read an owner")
        return real(self, state, ctx)

    monkeypatch.setattr(supervisor_module.TraversalAgent, "run", broken)
    path = write(tmp_path, "query\nHalcyon Ridge Minerals Ltd\nAcme Trading FZE\n")
    result, body = batch_json("--file", path, "--role", "analyst", "--actor", "A")
    assert result.exit_code == 1
    assert [row["status"] for row in body["rows"]] == ["FAILED", "SCREENED"]
    assert body["rows"][0]["agent"] == "Traversal" and body["rows"][0]["error_type"] == "ValueError"
    events = [r["event_type"] for r in AuditLog().records()]
    assert events == ["SCREEN_FAILED", "RECOMMENDED", "BATCH_RUN"]
    text = cli("screen-batch", "--file", path, "--role", "analyst", "--actor", "A")
    assert "the screen failed in the Traversal agent (ValueError)" in text.output


def test_a_row_that_cannot_be_run_is_refused_and_the_batch_goes_on(fresh_db, tmp_path):
    fresh_db("t0")
    path = write(
        tmp_path,
        HEADER
        + ",,,,lei:NOSUCHENTITY,\n"
        + "Acme Trading FZE,,,,,nosuchpack\n"
        + ",,,GB,,\n"
        + "Acme Trading FZE,,,,,\n",
    )
    result, body = batch_json("--file", path, "--role", "analyst", "--actor", "A")
    assert result.exit_code == 1
    assert [(row["status"], row["error_type"]) for row in body["rows"]] == [
        ("REFUSED", "ScreenUsageError"),
        ("REFUSED", "UnknownRulePack"),
        ("REFUSED", "EmptyRow"),
        ("SCREENED", None),
    ]
    text = cli("screen-batch", "--file", path, "--role", "analyst", "--actor", "A").output
    assert "not run (UnknownRulePack)  [rule pack nosuchpack]" in text


def test_an_analyst_is_shown_no_person_and_a_reviewer_is(fresh_db, tmp_path, entities, canonical):
    fresh_db("t0")
    person = next(row for row in entities if row.entity_type == "Person")
    person_id = canonical[person.ref]
    path = write(tmp_path, f"target_id\n{person_id}\n")
    result, body = batch_json("--file", path, "--role", "analyst", "--actor", "A")
    assert result.exit_code == 0, result.output
    assert body["rows"][0]["target_id"] == pseudonym_for(person_id, "Person")
    folder = Path(body["results"])
    for text in (
        result.output,
        (folder / "results.csv").read_text(encoding="utf-8"),
        (folder / "results.json").read_text(encoding="utf-8"),
        cli("screen-batch", "--file", path, "--role", "analyst", "--actor", "A").output,
    ):
        assert [value for value in person_pii(entities) if value in text] == []
    # The reviewer's batch is another file of results with the same batch id: overwritten.
    _, shown = batch_json("--file", path, "--role", "reviewer", "--actor", "R")
    assert shown["rows"][0]["target_id"] == person_id


def test_results_holding_a_masked_value_are_not_written(tmp_path):
    class Leaky:
        def withheld(self, text):
            return "secret" in text

    run = batch.BatchRun(
        batch_id="b1", input_sha256="0" * 64, snapshot_set_id="s", rule_pack="ofac", rows=[]
    )
    rows = [{"row": 1, "status": "REFUSED", "reasons": [], "candidates": ["secret"]}]
    rows[0] |= {name: None for name in batch.RESULT_COLUMNS if name not in rows[0]}
    with pytest.raises(RenderWithheld):
        batch.write_results(run, rows, Leaky(), "analyst", root=tmp_path)
    assert not (tmp_path / "batch").exists()


@pytest.mark.parametrize(
    ("args", "code", "message"),
    [
        (["--snapshot", "nosuchset"], 2, "No snapshot set"),
        (["--actor", " "], 2, "Give --actor"),
    ],
)
def test_a_batch_that_cannot_start_records_nothing(fresh_db, args, code, message):
    fresh_db("t0")
    base = ["--file", SAMPLE, "--role", "analyst", "--actor", "A"]
    result = cli("screen-batch", *base, *args)
    assert result.exit_code == code and message in result.output
    assert AuditLog().records() == []


def test_a_bad_file_is_refused_before_anything_runs(fresh_db, tmp_path):
    fresh_db("t0")
    path = write(tmp_path, "query,colour\nAcme,red\n")
    result = cli("screen-batch", "--file", path, "--role", "analyst", "--actor", "A")
    assert result.exit_code == 2 and "Unknown column(s) colour" in result.output
    missing = cli(
        "screen-batch", "--file", tmp_path / "none.csv", "--role", "analyst", "--actor", "A"
    )
    assert missing.exit_code == 2 and "Cannot read the batch file" in missing.output
