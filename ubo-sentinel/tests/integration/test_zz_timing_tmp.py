import time

import pytest
from scale_world import DENSE_TARGET
from test_scale import scale_db, world  # noqa: F401

from ubo_sentinel.agents.base import ScreenRequest
from ubo_sentinel.agents.supervisor import Supervisor
from ubo_sentinel.audit.log import AuditLog
from ubo_sentinel.models import canonical
from ubo_sentinel.pipeline.db import connect

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_timing(scale_db, ontology, tmp_path, monkeypatch):
    calls = []
    original = canonical.canonical_json

    def counted(obj):
        started = time.perf_counter()
        out = original(obj)
        calls.append((time.perf_counter() - started, len(out)))
        return out

    monkeypatch.setattr(canonical, "canonical_json", counted)
    from collections import defaultdict

    from ubo_sentinel.agents import audit as audit_agent
    from ubo_sentinel.audit import log as log_module
    from ubo_sentinel.models.audit_event import AuditEvent
    from ubo_sentinel.models.decision import Decision

    spent = defaultdict(float)

    def wrap(owner, name, label):
        inner = getattr(owner, name)

        def timed(*args, **kwargs):
            started = time.perf_counter()
            try:
                return inner(*args, **kwargs)
            finally:
                spent[label] += time.perf_counter() - started

        monkeypatch.setattr(owner, name, timed)

    wrap(log_module, "canonical_json", "log.canonical_json")
    wrap(log_module, "sha256_hex", "log.sha256_hex")
    wrap(audit_agent, "sha256_hex", "agent.sha256_hex")
    wrap(log_module.AuditLog, "_checked", "log._checked")
    wrap(log_module.AuditLog, "_write_view", "log._write_view")
    wrap(log_module, "decision_of", "log.decision_of")
    wrap(log_module.json, "loads", "json.loads")
    original_validate = Decision.model_validate.__func__
    original_event = AuditEvent.model_validate.__func__

    def decision_validate(cls, *args, **kwargs):
        started = time.perf_counter()
        try:
            return original_validate(cls, *args, **kwargs)
        finally:
            spent["Decision.validate"] += time.perf_counter() - started

    def event_validate(cls, *args, **kwargs):
        started = time.perf_counter()
        try:
            return original_event(cls, *args, **kwargs)
        finally:
            spent["AuditEvent.validate"] += time.perf_counter() - started

    monkeypatch.setattr(Decision, "model_validate", classmethod(decision_validate))
    monkeypatch.setattr(AuditEvent, "model_validate", classmethod(event_validate))
    for run in range(2):
        spent.clear()
        supervisor = Supervisor(ontology, AuditLog(tmp_path / f"log{run}"))
        con = connect(read_only=True)
        calls.clear()
        started = time.perf_counter()
        outcome = supervisor.run(
            ScreenRequest(target_id=f"opensanctions:{DENSE_TARGET}", snapshot="latest"), con
        )
        total = time.perf_counter() - started
        con.close()
        print("RUN", run, round(total, 2))
        for agent in outcome.trace:
            print("TRACE", agent["agent"], round(agent["seconds"], 3))
        big = [c for c in calls if c[1] > 100_000]
        print("CANONICAL big", len(big), round(sum(c[0] for c in big), 3), "all", len(calls))
        for label, seconds in sorted(spent.items(), key=lambda item: -item[1]):
            print("SPENT", label, round(seconds, 3))
    from ubo_sentinel.agents import guardrail
    from ubo_sentinel.agents.explainer import render_memo
    from ubo_sentinel.models.memo import Memo

    memo = Memo.model_validate(outcome.decision.memo_json)

    def clock(name, fn):
        started = time.perf_counter()
        out = fn()
        print("STEP", name, round(time.perf_counter() - started, 3))
        return out

    dumped = clock("dump", lambda: memo.model_dump(mode="json"))
    clock("validate", lambda: Memo.model_validate(dumped))
    clock("uncited", memo.uncited)
    clock("dangling", memo.dangling)
    text = clock("render", lambda: render_memo(memo))
    clock("prose", lambda: guardrail.check_prose(text, memo))
    clock("citations", memo.citations)
    assert False
