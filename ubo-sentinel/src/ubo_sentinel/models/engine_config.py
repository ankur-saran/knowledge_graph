"""The engine constants that can change a decision, from one validated file (Step 23).

`config/engine.yaml` holds what was written in code before: the query-time
values (`query:`) and the build-time ones (`build:`). Its hash is part of every
`decision_id`; the build section's hash is a Silver build parameter. No
environment variable overrides a value (determinism): another file is chosen
only by its path, `UBO_ENGINE_CONFIG`, as the ontology is by `UBO_ONTOLOGY`.
"""

import os
from functools import cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from ubo_sentinel.models.canonical import sha256_hex
from ubo_sentinel.models.provenance import Confidence

ENGINE_CONFIG_ENV_VAR = "UBO_ENGINE_CONFIG"
# src/ubo_sentinel/models/engine_config.py -> the repository root. The constants
# are read when modules are imported, so the default does not depend on the
# working directory.
DEFAULT_ENGINE_CONFIG_PATH = Path(__file__).resolve().parents[3] / "config" / "engine.yaml"


class _Section(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class QueryConfig(_Section):
    resolve_floor: Confidence
    candidate_cap: int = Field(ge=1)
    max_down_nodes: int = Field(ge=0)
    component_steps_per_path: int = Field(ge=1)


class BuildConfig(_Section):
    link_floor: Confidence
    link_candidate_cap: int = Field(ge=1)
    link_block_max: int = Field(ge=0)
    block_prefix_length: int = Field(ge=1)


class EngineConfig(_Section):
    query: QueryConfig
    build: BuildConfig

    @property
    def engine_config_hash(self) -> str:
        """Over the parsed values, so a comment or a reformatted file changes nothing."""
        return sha256_hex(self.model_dump(mode="json"))

    @property
    def build_hash(self) -> str:
        """Over the build section alone: what decides the rows Silver and Gold hold."""
        return sha256_hex(self.build.model_dump(mode="json"))


def engine_config_path() -> Path:
    return Path(os.environ.get(ENGINE_CONFIG_ENV_VAR) or DEFAULT_ENGINE_CONFIG_PATH)


@cache
def load_engine_config(path: Path) -> EngineConfig:
    """Load and validate one file. Raises `OSError`, `yaml.YAMLError` or `ValidationError`."""
    with path.open(encoding="utf-8") as f:
        return EngineConfig.model_validate(yaml.safe_load(f))


def engine_config() -> EngineConfig:
    """The configuration this process runs with."""
    return load_engine_config(engine_config_path())
