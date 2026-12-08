"""Who may run what, and what each role is shown."""

from pathlib import Path

import pytest
from e2e import cli, person_pii, screen_gold
from llm_fakes import FakeClient, good_prose
from real_format import SAMPLES

from ubo_sentinel import schedule
from ubo_sentinel.agents import investigator, llm_prose
from ubo_sentinel.agents import supervisor as supervisor_module
from ubo_sentinel.agents.base import ScreenRequest
from ubo_sentinel.agents.supervisor import Supervisor
from ubo_sentinel.audit.log import AuditLog, var_dir
from ubo_sentinel.audit.review import review_decision
from ubo_sentinel.cli.app import app
from ubo_sentinel.cli.show import decision_text
from ubo_sentinel.llm import annotation as annotations
from ubo_sentinel.models.canonical import canonical_json
from ubo_sentinel.models.memo import Memo
from ubo_sentinel.pipeline.extraction.run import run_extraction

pytestmark = pytest.mark.integration

ROLES = ["analyst", "reviewer", "auditor", "engineer"]


def registered_commands():
    """Every command on the CLI, named as the permission matrix names it."""
    names = {c.name or c.callback.__name__.replace("_", "-") for c in app.registered_commands}
    for group in app.registered_groups:
        for command in group.typer_instance.registered_commands:
            names.add(f"{group.name}-{command.name or command.callback.__name__}")
    return names


def test_every_command_is_in_the_permission_matrix(ontology):
    in_matrix = set().union(*(spec.commands for spec in ontology.roles.values()))
    assert registered_commands() == in_matrix


# The cheapest call of each command that does what the command is for.
ARGS = {
    "download": ["download"],
    "ingest": ["ingest", "--source", "fixtures"],
    "refresh": ["refresh", "--path", str(SAMPLES)],
    "sample": ["sample", "--path", str(SAMPLES), "--n", "2"],
    "normalize": ["normalize"],
    "bench": ["bench", "--lei-file", "tests/data/fixture_leis.txt", "--snapshot", "fixtures"],
    "build-graph": ["build-graph"],
    "eval": ["eval", "--suite", "er"],
    "screen": ["screen", "Acme Trading FZE", "--actor", "someone"],
    # One row that resolves: every row screened, so a permitted role exits 0.
    "screen-batch": ["screen-batch", "--file", "tests/data/batch_one.csv", "--actor", "someone"],
    # The scheduler is a fake here: no task or cron line is written.
    "schedule-install": ["schedule", "install", "--daily", "06:30"],
    "schedule-show": ["schedule", "show"],
    "schedule-remove": ["schedule", "remove"],
    "review": ["review"],
    # Records nothing, so every role may run it: `auditor` is read-only.
    "monitor": ["monitor", "--dry-run"],
    "audit-verify": ["audit", "verify"],
    "audit-replay": ["audit", "replay", "{decision_id}"],
    # Rebuilds a recorded annotation's input; never calls a model.
    "audit-replay-annotation": ["audit", "replay-annotation", "{annotation_id}"],
    "audit-replay-investigation": ["audit", "replay-investigation", "{investigation_id}"],
    "investigate": ["investigate", "{decision_id}", "Who else?", "--no-llm"],
    # Prints the command that starts the UI: no server is started under test.
    "ui": ["ui", "--dry-run"],
    # Files under UBO_VAR; the roles that may read the graph (an analyst's masked).
    "export-neo4j": ["export", "neo4j", "--snapshot", "fixtures"],
    # The match cards are code and need no flag; a model is asked only with UBO_LLM on.
    "annotate": ["annotate", "{decision_id}", "--feature", "match"],
    # The parser only: no model is asked unless UBO_LLM_EXTRACT is on.
    "extract": [
        "extract", "eval/extraction/doc-02-narrative.txt",
        "--subject", "lei:FXS01TARGET000000000", "--actor", "someone",
    ],
    # With no proposal id, the queue.
    "extract-review": ["extract-review"],
    "audit-replay-extraction": ["audit", "replay-extraction", "{extraction_id}"],
}  # fmt: skip


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("command", sorted(ARGS))
def test_each_role_runs_exactly_its_commands(
    fresh_db, publishers, ontology, monkeypatch, command, role
):
    assert set(ARGS) == registered_commands()
    monkeypatch.setattr(schedule, "run_command", lambda args, stdin=None: (0, ""))
    fresh_db("t0")
    log = AuditLog()
    decision = Supervisor(ontology, log).run(ScreenRequest(query="Vostrek Maritime LLC")).decision
    annotation_id = ""
    if command == "audit-replay-annotation":
        found, _ = llm_prose.annotate_prose(decision, ontology, FakeClient(good_prose), "m", 1000)
        annotations.record(log, ontology, found, "someone", "reviewer", decision.created_at)
        annotation_id = found.annotation_id
    investigation_id = ""
    if command == "audit-replay-investigation":
        found, _ = investigator.run_investigation(
            log, ontology, decision.decision_id, "Who else?", "someone", "reviewer",
            decision.created_at,
        )  # fmt: skip
        investigation_id = found.investigation_id
    extraction_id = ""
    if command == "audit-replay-extraction":
        extraction, _ = run_extraction(
            log, ontology, Path("eval/extraction/doc-02-narrative.txt"),
            "lei:FXS01TARGET000000000", "fixtures", "someone", "reviewer", decision.created_at,
            var_dir(),
        )  # fmt: skip
        extraction_id = extraction.extraction_id
    args = [
        arg.format(
            decision_id=decision.decision_id,
            annotation_id=annotation_id,
            investigation_id=investigation_id,
            extraction_id=extraction_id,
        )
        for arg in ARGS[command]
    ]

    result = cli(*args, "--role", role)
    permitted = command in ontology.roles[role].commands
    if permitted:
        assert result.exit_code == 0, result.output
    else:
        assert result.exit_code == 1 and "is not permitted" in result.output


# --- what each role is shown ---------------------------------------------------------------


@pytest.fixture
def decisions(fresh_con, ontology, gold):
    con, (t0,) = fresh_con("t0")
    supervisor = Supervisor(ontology, AuditLog())
    return {s.id: screen_gold(supervisor, s, t0, con).decision for s in gold}


def test_an_analyst_is_shown_no_person_in_any_scenario(decisions, ontology, entities):
    pii = person_pii(entities)
    shown_somewhere = set()
    for scenario_id, decision in decisions.items():
        for as_json in (False, True):
            text = decision_text(decision, "analyst", ontology, as_json=as_json)
            assert [value for value in pii if value in text] == [], scenario_id
        # The reviewer sees every person the memo describes. (The text names only
        # the entities a claim is about; the JSON view holds the entity table.)
        memo = Memo.model_validate(decision.memo_json)
        persons = [e.legal_name for e in memo.entities if e.entity_type == "Person"]
        shown = decision_text(decision, "reviewer", ontology, as_json=True)
        assert all(name in shown for name in persons), scenario_id
        shown_somewhere.update(persons)
    # The sweep looked at persons, not at an empty set.
    assert len(shown_somewhere) >= 4


def test_a_decision_is_the_same_whoever_screens(fresh_con, ontology, gold):
    con, (t0,) = fresh_con("t0")
    payloads = {}
    for role in ("analyst", "reviewer"):
        supervisor = Supervisor(ontology)
        payloads[role] = [
            canonical_json(
                screen_gold(supervisor, s, t0, con, role=role).decision.canonical_payload()
            )
            for s in gold
        ]
    assert payloads["analyst"] == payloads["reviewer"]


def test_a_failure_shows_an_analyst_no_data(fresh_db, monkeypatch, entities):
    """An exception's text may quote the record it failed on: here, a person's name."""
    fresh_db("t0")

    def broken(self, state, ctx):
        raise ValueError("cannot read the owner Dmitri Volkanov (Дмитрий Волканов)")

    monkeypatch.setattr(supervisor_module.TraversalAgent, "run", broken)
    result = cli("screen", "Halcyon Ridge Minerals Ltd")
    assert result.exit_code == 1 and "(ValueError)" in result.output
    assert [value for value in person_pii(entities) if value in result.output] == []
    # The log, which only the governed roles read, keeps the whole error.
    assert "Dmitri Volkanov" in AuditLog().records()[0]["note"]


def test_who_may_write_and_who_may_review(fresh_db, ontology):
    fresh_db("t0")
    log = AuditLog()
    for role in ("auditor", "engineer"):
        with pytest.raises(PermissionError):
            Supervisor(ontology, log).run(ScreenRequest(query="Acme Trading FZE", role=role))
    decision = Supervisor(ontology, log).run(ScreenRequest(query="Acme Trading FZE")).decision
    for role in ("analyst", "auditor", "engineer"):
        with pytest.raises(PermissionError):
            review_decision(
                log,
                ontology,
                decision.decision_id,
                action="approve",
                actor="someone",
                role=role,
                now=lambda: decision.created_at,
            )
    assert [event["event_type"] for event in log.records()] == ["RECOMMENDED"]
