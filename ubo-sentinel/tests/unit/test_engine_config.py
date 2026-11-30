"""Step 23: the engine constants that can change a decision, in `config/engine.yaml`."""

import pytest
import yaml
from pydantic import ValidationError

from ubo_sentinel.agents.base import ScreenRequest
from ubo_sentinel.agents.supervisor import Supervisor
from ubo_sentinel.audit.log import AuditLog
from ubo_sentinel.graph import entity_resolution, projection
from ubo_sentinel.models.decision import compute_decision_id
from ubo_sentinel.models.engine_config import (
    DEFAULT_ENGINE_CONFIG_PATH,
    ENGINE_CONFIG_ENV_VAR,
    engine_config,
    engine_config_path,
    load_engine_config,
)
from ubo_sentinel.pipeline import entity_linking, transformer
from ubo_sentinel.pipeline.bronze import resolve_set
from ubo_sentinel.pipeline.silver import SilverError
from ubo_sentinel.rules.engine import RuleEngine
from ubo_sentinel.rules.pack import load_rule_pack, pack_path


def test_the_shipped_file_holds_what_the_code_reads():
    config = engine_config()
    assert engine_config_path() == DEFAULT_ENGINE_CONFIG_PATH
    assert (
        entity_resolution.RESOLVE_FLOOR,
        entity_resolution.CANDIDATE_CAP,
        projection.MAX_DOWN_NODES,
    ) == (0.75, 5000, 200)
    assert config.query.resolve_floor == entity_resolution.RESOLVE_FLOOR
    assert (
        entity_linking.LINK_FLOOR,
        entity_linking.LINK_CANDIDATE_CAP,
        entity_linking.LINK_BLOCK_MAX,
        entity_linking.BLOCK_PREFIX_LENGTH,
    ) == (0.85, 500, 20_000, 4)
    engine = RuleEngine(load_rule_pack(pack_path("ofac")))
    assert engine.steps_per_path == config.query.component_steps_per_path == 100


def test_the_hash_is_over_the_values_not_the_file(tmp_path):
    raw = yaml.safe_load(DEFAULT_ENGINE_CONFIG_PATH.read_text(encoding="utf-8"))
    plain = tmp_path / "plain.yaml"
    plain.write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert load_engine_config(plain).engine_config_hash == engine_config().engine_config_hash
    raw["query"]["candidate_cap"] = 4000
    changed = tmp_path / "changed.yaml"
    changed.write_text(yaml.safe_dump(raw), encoding="utf-8")
    other = load_engine_config(changed)
    assert other.engine_config_hash != engine_config().engine_config_hash
    # A query value leaves the build section, and so what Silver holds, alone.
    assert other.build_hash == engine_config().build_hash


@pytest.mark.parametrize(
    "mutate",
    [
        lambda raw: raw["query"].pop("resolve_floor"),
        lambda raw: raw["build"].update(link_floor=1.5),
        lambda raw: raw.update(extra={"x": 1}),
        lambda raw: raw["query"].update(max_paths=10),
    ],
    ids=["missing", "out_of_range", "unknown_section", "unknown_key"],
)
def test_a_malformed_file_is_refused(tmp_path, mutate):
    raw = yaml.safe_load(DEFAULT_ENGINE_CONFIG_PATH.read_text(encoding="utf-8"))
    mutate(raw)
    path = tmp_path / "engine.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_engine_config(path)


def test_another_file_is_chosen_by_its_path_only(monkeypatch, tmp_path):
    path = tmp_path / "engine.yaml"
    path.write_text(DEFAULT_ENGINE_CONFIG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv(ENGINE_CONFIG_ENV_VAR, str(path))
    assert engine_config_path() == path
    # No variable sets a value: the same values, the same hash, whichever file holds them.
    assert (
        engine_config().engine_config_hash
        == load_engine_config(DEFAULT_ENGINE_CONFIG_PATH).engine_config_hash
    )


def test_the_hash_is_part_of_the_decision_id():
    args = ("lei:X", "x", {"d": "s"}, "pack", "0.1.0", 5, "graph", 6)
    legacy = compute_decision_id(*args)
    one = compute_decision_id(*args, engine_config_hash="a" * 64)
    two = compute_decision_id(*args, engine_config_hash="b" * 64)
    assert len({legacy, one, two}) == 3
    # A decision recorded before the hash existed keeps its id.
    assert compute_decision_id(*args, engine_config_hash=None) == legacy


def test_a_decision_records_the_hash_and_the_event_the_values(con, graph_t0, ontology, tmp_path):
    log = AuditLog(tmp_path / "log")
    outcome = Supervisor(ontology, log).run(
        ScreenRequest(query="Acme Trading FZE", snapshot=graph_t0), con
    )
    config = engine_config()
    assert outcome.decision.engine_config_hash == config.engine_config_hash
    assert outcome.decision.canonical_payload()["engine_config_hash"] == config.engine_config_hash
    (event,) = [e for e in log.records() if e["event_type"] == "RECOMMENDED"]
    assert event["payload"]["engine_config"] == config.model_dump(mode="json")


def test_silver_built_under_other_build_values_is_refused(con, graph_t0, ontology, monkeypatch):
    snapshot_set = resolve_set(con, graph_t0)
    config = engine_config()
    other = config.model_copy(
        update={"build": config.build.model_copy(update={"block_prefix_length": 5})}
    )
    assert other.build_hash != config.build_hash
    monkeypatch.setattr(transformer, "engine_config", lambda: other)
    with pytest.raises(SilverError, match="--rebuild"):
        transformer.build_silver(con, snapshot_set, ontology)
