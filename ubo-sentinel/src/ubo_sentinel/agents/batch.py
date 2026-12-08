"""Batch screening (Step 24): one CSV of queries, one ordinary screen per row.

Not a step of a screen. Every row goes through the `Supervisor` on one read
connection, so each is the decision `ubo screen` would make: the same id, one
audit append per new decision under the log's lock, nothing appended for a
decision already on record. A row whose screen fails is a `SCREEN_FAILED`
event (the Supervisor writes it) and the batch goes on; a row that cannot be
run (no query, an unknown target id or rule pack) is refused and the batch goes
on. A row with several candidates is a disambiguation: nothing is picked for
the analyst.

The batch is recorded once, as a `BATCH_RUN` run event whose id is taken over
the input file's bytes, the resolved set and the rule pack, naming each row's
decision id or outcome. The results under `<UBO_VAR>/batch/<batch id>/` are
derived copies, masked for the role, and never read back.
"""

import csv
import hashlib
import io
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import duckdb
from pydantic import BaseModel, ConfigDict

from ubo_sentinel.agents.base import ScreenRequest, ScreenUsageError
from ubo_sentinel.agents.supervisor import (
    NeedsDisambiguation,
    Recommended,
    ScreenFailed,
    Supervisor,
)
from ubo_sentinel.audit.log import AuditLog, var_dir
from ubo_sentinel.models import audit_event
from ubo_sentinel.models.canonical import canonical_json, short_id
from ubo_sentinel.models.ontology import OntologyConfig
from ubo_sentinel.present import Masker, RenderWithheld
from ubo_sentinel.rules.pack import RulePack, UnknownRulePack, load_rule_pack, pack_path

RUN_EVENT = "BATCH_RUN"
RUN_PREFIX = audit_event.RUN_PREFIX[RUN_EVENT]

# The columns a batch file may hold. `rule_pack` overrides `--rule-pack` for its row.
COLUMNS = ("query", "lei", "registration_number", "jurisdiction", "target_id", "rule_pack")
# A row names what to screen by one of these.
_SUBJECT_COLUMNS = ("query", "lei", "registration_number", "target_id")

# SCREENED: a decision (recorded now or already on record). NEEDS_PICK: several
# candidates. FAILED: an agent raised (a SCREEN_FAILED event). REFUSED: the row
# cannot be run as written.
RowStatus = Literal["SCREENED", "NEEDS_PICK", "FAILED", "REFUSED"]

# The columns of `results.csv`, in order.
RESULT_COLUMNS = (
    "row",
    "status",
    "recommendation",
    "reasons",
    "decision_id",
    "target_id",
    "rule_pack",
    "candidates",
    "agent",
    "error_type",
    "recorded",
)


class BatchError(ValueError):
    """The batch file cannot be read as a batch: not UTF-8, an unknown column, no rows."""


@dataclass(frozen=True)
class BatchRow:
    """One line of the batch file, numbered from 1 after the header; an empty cell is None."""

    number: int
    query: str | None = None
    lei: str | None = None
    registration_number: str | None = None
    jurisdiction: str | None = None
    target_id: str | None = None
    rule_pack: str | None = None


def read_batch(data: bytes) -> list[BatchRow]:
    """The rows of a batch file's bytes. Raises `BatchError`."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise BatchError("The batch file is not UTF-8.") from exc
    reader = csv.DictReader(io.StringIO(text, newline=""))
    header = [name.strip() for name in reader.fieldnames or []]
    if not header:
        raise BatchError("The batch file is empty: it needs a header row.")
    unknown = sorted(set(header) - set(COLUMNS))
    if unknown:
        raise BatchError(
            f"Unknown column(s) {', '.join(unknown)}; a batch file may hold {', '.join(COLUMNS)}."
        )
    if not set(header) & set(_SUBJECT_COLUMNS):
        raise BatchError(f"The batch file needs one of the columns {', '.join(_SUBJECT_COLUMNS)}.")
    reader.fieldnames = header
    rows = []
    for number, record in enumerate(reader, start=1):
        if None in record:
            raise BatchError(f"Row {number} has more cells than the header.")
        values = {name: (value or "").strip() or None for name, value in record.items()}
        rows.append(BatchRow(number=number, **values))
    if not rows:
        raise BatchError("The batch file has a header and no rows.")
    return rows


def input_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def batch_id(input_sha: str, snapshot_set_id: str, rule_pack: str) -> str:
    """Over what the batch read: the file's bytes, the resolved set and the pack."""
    return short_id([input_sha, snapshot_set_id, rule_pack])


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RowResult(_Model):
    """What one row came to. Ids only: never a name, so the record names no one."""

    row: int
    status: RowStatus
    rule_pack: str
    decision_id: str | None = None
    recommendation: str | None = None
    reasons: list[str] = []
    target_id: str | None = None
    # A disambiguation: the candidates' entity ids, best first.
    candidates: list[str] = []
    # A failed screen: the agent and the exception's type (its text is in the
    # SCREEN_FAILED event); a refused row: the error's type.
    agent: str | None = None
    error_type: str | None = None


class BatchRun(_Model):
    """One batch, as the `BATCH_RUN` event records it."""

    batch_id: str
    input_sha256: str
    snapshot_set_id: str
    rule_pack: str
    rows: list[RowResult]

    def counts(self) -> dict[str, int]:
        found = Counter(row.status for row in self.rows)
        return {status: found[status] for status in ("SCREENED", "NEEDS_PICK", "FAILED", "REFUSED")}


@dataclass(frozen=True)
class Screened:
    """A row's result and whether its decision was recorded by this run (not in the record)."""

    result: RowResult
    is_new: bool = False


def _pack(name: str, packs: dict[str, RulePack | UnknownRulePack]) -> RulePack:
    if name not in packs:
        try:
            packs[name] = load_rule_pack(pack_path(name))
        except UnknownRulePack as exc:
            packs[name] = exc
    found = packs[name]
    if isinstance(found, UnknownRulePack):
        raise found
    return found


def screen_rows(
    supervisor: Supervisor,
    con: duckdb.DuckDBPyConnection,
    rows: list[BatchRow],
    *,
    snapshot_set_id: str,
    rule_pack: str,
    role: str,
    actor: str,
) -> list[Screened]:
    """Screen every row on one connection, in order. Raises what the Supervisor raises
    for the batch as a whole (`DeterminismViolation`, `AuditChainError`,
    `PermissionError`, `GraphNotBuilt`); a row's own fault is that row's result."""
    packs: dict[str, RulePack | UnknownRulePack] = {}
    results = []
    for row in rows:
        name = row.rule_pack or rule_pack
        refused = RowResult(row=row.number, status="REFUSED", rule_pack=name)
        if not any(getattr(row, column) for column in _SUBJECT_COLUMNS):
            results.append(Screened(refused.model_copy(update={"error_type": "EmptyRow"})))
            continue
        request = ScreenRequest(
            query=row.query or "",
            lei=row.lei,
            registration_number=row.registration_number,
            jurisdiction=row.jurisdiction,
            target_id=row.target_id,
            snapshot=snapshot_set_id,
            rule_pack=name,
            role=role,
            actor=actor,
        )
        try:
            outcome = supervisor.run(request, con, _pack(name, packs))
        except (UnknownRulePack, ScreenUsageError) as exc:
            results.append(Screened(refused.model_copy(update={"error_type": type(exc).__name__})))
            continue
        results.append(_result(row.number, name, outcome))
    return results


def _result(
    number: int, name: str, outcome: Recommended | NeedsDisambiguation | ScreenFailed
) -> Screened:
    if isinstance(outcome, Recommended):
        decision = outcome.decision
        return Screened(
            RowResult(
                row=number,
                status="SCREENED",
                rule_pack=name,
                decision_id=decision.decision_id,
                recommendation=decision.recommendation,
                reasons=list(decision.reasons),
                target_id=decision.target_id,
            ),
            outcome.is_new,
        )
    if isinstance(outcome, NeedsDisambiguation):
        return Screened(
            RowResult(
                row=number,
                status="NEEDS_PICK",
                rule_pack=name,
                candidates=[match.entity_id for match in outcome.candidates],
            )
        )
    return Screened(
        RowResult(
            row=number,
            status="FAILED",
            rule_pack=name,
            agent=outcome.agent,
            error_type=outcome.error_type,
        )
    )


# --- the record ---------------------------------------------------------------------


def run_decision_id(run: BatchRun) -> str:
    return f"{RUN_PREFIX}{run.batch_id}"


class _AlreadyRecorded(Exception):
    pass


def record_batch(
    log: AuditLog,
    ontology: OntologyConfig,
    run: BatchRun,
    *,
    actor: str,
    role: str,
    now: Callable[[], datetime],
) -> bool:
    """Append the batch's event, once. False when the same batch is already on record."""
    decision_id = run_decision_id(run)

    def guard(records: list[dict[str, Any]]) -> None:
        if any(record["decision_id"] == decision_id for record in records):
            raise _AlreadyRecorded

    try:
        log.append(
            ontology=ontology,
            decision_id=decision_id,
            event_type=RUN_EVENT,
            actor=actor,
            role=role,
            created_at=now(),
            payload={"batch": run.model_dump(mode="json")},
            guard=guard,
        )
    except _AlreadyRecorded:
        return False
    return True


# --- what the role is shown -----------------------------------------------------------


def shown_rows(screened: list[Screened], masker: Masker) -> list[dict[str, Any]]:
    """Each row as the role may see it: a masked entity by its pseudonym."""
    rows = []
    for item in screened:
        row = item.result.model_dump(mode="json")
        row["target_id"] = masker.id(row["target_id"]) if row["target_id"] else None
        row["candidates"] = [masker.id(entity_id) for entity_id in row["candidates"]]
        status = item.result.status
        row["recorded"] = ("new" if item.is_new else "on record") if status == "SCREENED" else None
        rows.append(row)
    return rows


def results_csv(rows: list[dict[str, Any]]) -> str:
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(RESULT_COLUMNS)
    for row in rows:
        cells = row | {
            "reasons": ";".join(row["reasons"]),
            "candidates": ";".join(row["candidates"]),
        }
        writer.writerow(["" if cells[name] is None else cells[name] for name in RESULT_COLUMNS])
    return out.getvalue()


def results_json(run: BatchRun, rows: list[dict[str, Any]]) -> str:
    body = {
        "batch_id": run.batch_id,
        "input_sha256": run.input_sha256,
        "snapshot_set_id": run.snapshot_set_id,
        "rule_pack": run.rule_pack,
        "counts": run.counts(),
        "rows": rows,
    }
    return canonical_json(body).decode("utf-8") + "\n"


def write_results(
    run: BatchRun, rows: list[dict[str, Any]], masker: Masker, role: str, root: Path | None = None
) -> Path:
    """`<UBO_VAR>/batch/<batch id>/results.csv` and `results.json`, masked for the role.

    Both are checked before either is written: one that still holds a masked
    value raises `RenderWithheld` and nothing is written.
    """
    texts = {"results.csv": results_csv(rows), "results.json": results_json(run, rows)}
    for name, text in texts.items():
        if masker.withheld(text):
            raise RenderWithheld(
                f"The batch {name} is not written: it held a value masked for role '{role}'."
            )
    folder = (var_dir() if root is None else root) / "batch" / run.batch_id
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in texts.items():
        temporary = folder / f"{name}.tmp"
        temporary.write_text(text, encoding="utf-8", newline="\n")
        temporary.replace(folder / name)
    return folder


def summary_lines(run: BatchRun, rows: list[dict[str, Any]]) -> list[str]:
    """The summary table as `ubo screen-batch` prints it, from the rows as shown."""
    lines = [
        f"Batch {run.batch_id}: {len(rows)} rows, snapshot set {run.snapshot_set_id},"
        f" rule pack {run.rule_pack}",
        f"  {'row':>4}  {'status':<10}  {'outcome':<8}  detail",
    ]
    for row in rows:
        status = row["status"]
        if status == "SCREENED":
            outcome = row["recommendation"]
            reasons = ", ".join(row["reasons"]) or "no reasons"
            detail = f"{row['decision_id']}  {row['target_id'] or 'not found'}  {reasons}"
            detail += f"  ({row['recorded']})"
        elif status == "NEEDS_PICK":
            outcome = ""
            detail = (
                f"{len(row['candidates'])} candidates: {', '.join(row['candidates'])};"
                " give the row a target_id"
            )
        elif status == "FAILED":
            outcome = "REVIEW"
            detail = (
                f"the screen failed in the {row['agent']} agent ({row['error_type']}):"
                " not screened; the audit log holds the error"
            )
        else:
            outcome = ""
            detail = f"not run ({row['error_type']})"
        if row["rule_pack"] != run.rule_pack:
            detail += f"  [rule pack {row['rule_pack']}]"
        lines.append(f"  {row['row']:>4}  {status:<10}  {outcome:<8}  {detail}")
    counts = run.counts()
    recorded = sum(row["recorded"] == "new" for row in rows)
    lines.append(
        f"Summary: {counts['SCREENED']} screened ({recorded} recorded,"
        f" {counts['SCREENED'] - recorded} already on record), {counts['NEEDS_PICK']} need a"
        f" pick, {counts['FAILED']} failed, {counts['REFUSED']} refused"
    )
    return lines
