import cProfile
import pstats

import pytest
from scale_world import DENSE_TARGET
from test_scale import scale_db, world  # noqa: F401

from ubo_sentinel.agents.base import ScreenRequest
from ubo_sentinel.agents.supervisor import Supervisor
from ubo_sentinel.audit.log import AuditLog
from ubo_sentinel.pipeline.db import connect

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_profile(scale_db, ontology, tmp_path):
    supervisor = Supervisor(ontology, AuditLog(tmp_path / "log"))
    con = connect(read_only=True)
    profile = cProfile.Profile()
    profile.enable()
    outcome = supervisor.run(
        ScreenRequest(target_id=f"opensanctions:{DENSE_TARGET}", snapshot="latest"), con
    )
    profile.disable()
    con.close()
    print("WARNINGS", outcome.decision.guardrail_warnings)
    for agent in outcome.trace if hasattr(outcome, "trace") else []:
        print("TRACE", agent.get("agent"), agent.get("seconds"))
    pstats.Stats(profile).sort_stats("cumulative").print_stats(35)
    assert False
