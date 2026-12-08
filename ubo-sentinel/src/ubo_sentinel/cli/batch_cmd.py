"""`ubo screen-batch`: screen every row of a CSV file, as `ubo screen` would, on one connection."""

import json
from pathlib import Path
from typing import Annotated

import duckdb
import typer
import yaml
from pydantic import ValidationError

from ubo_sentinel.agents import batch
from ubo_sentinel.agents.audit import DeterminismViolation
from ubo_sentinel.agents.supervisor import Supervisor, utc_now
from ubo_sentinel.audit.log import AuditChainError, AuditLog
from ubo_sentinel.cli.app import ONTOLOGY_PATH, app, require_role
from ubo_sentinel.cli.screen_cmd import EXIT_NEEDS_PICK
from ubo_sentinel.cli.show import RenderWithheld, audit_head, utf8_stdout
from ubo_sentinel.graph.store import GraphNotBuilt
from ubo_sentinel.models.ontology import load_ontology
from ubo_sentinel.pipeline import bronze
from ubo_sentinel.pipeline.bronze import UnknownSnapshotSet, resolve_set
from ubo_sentinel.pipeline.db import connect
from ubo_sentinel.present import Masker, guarded
from ubo_sentinel.rules.pack import DEFAULT_PACK


@app.command("screen-batch")
def screen_batch(
    file: Annotated[
        Path,
        typer.Option(
            "--file",
            help="A CSV with the columns query, lei, registration_number, jurisdiction,"
            " target_id and rule_pack (any of them; a row's rule_pack overrides --rule-pack).",
        ),
    ],
    role: Annotated[str, typer.Option("--role", help="analyst or reviewer.")],
    actor: Annotated[str, typer.Option("--actor", help="Who is screening.")],
    snapshot: Annotated[
        str, typer.Option("--snapshot", help="Snapshot set: fixtures, real, latest or a set id.")
    ] = bronze.ALIAS_FIXTURES,
    rule_pack: Annotated[
        str, typer.Option("--rule-pack", help="Rule pack name: a file in rules/.")
    ] = DEFAULT_PACK,
    as_json: Annotated[bool, typer.Option("--json", help="Print the results as JSON.")] = False,
) -> None:
    """Screen each row of a file: one decision, or one disambiguation, per row.

    Exit 0 when every row was screened, 3 when some need a pick, 1 when a screen
    failed or a row could not be run.
    """
    require_role(role, "screen-batch")
    utf8_stdout()
    if not actor.strip():
        typer.echo("Give --actor: a batch is screened by someone.", err=True)
        raise typer.Exit(code=2)
    try:
        data = file.read_bytes()
        rows = batch.read_batch(data)
        ontology = load_ontology(ONTOLOGY_PATH)
        log = AuditLog()
        con = connect(read_only=True)
    except batch.BatchError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    except duckdb.Error as exc:
        typer.echo(f"Cannot open the database: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        typer.echo(f"Cannot read the batch file or the ontology: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    try:
        try:
            set_id = resolve_set(con, snapshot).snapshot_set_id
            screened = batch.screen_rows(
                Supervisor(ontology, log),
                con,
                rows,
                snapshot_set_id=set_id,
                rule_pack=rule_pack,
                role=role,
                actor=actor,
            )
        except UnknownSnapshotSet as exc:
            typer.echo(f"{exc} Run 'ubo ingest' first.", err=True)
            raise typer.Exit(code=2) from exc
        except (GraphNotBuilt, AuditChainError, PermissionError) as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        except DeterminismViolation as exc:
            typer.echo(f"DETERMINISM VIOLATION: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        run = batch.BatchRun(
            batch_id=batch.batch_id(batch.input_sha256(data), set_id, rule_pack),
            input_sha256=batch.input_sha256(data),
            snapshot_set_id=set_id,
            rule_pack=rule_pack,
            rows=[item.result for item in screened],
        )
        masker = Masker(con, [set_id], role, ontology)
    finally:
        con.close()

    try:
        recorded = batch.record_batch(log, ontology, run, actor=actor, role=role, now=utc_now)
        shown = batch.shown_rows(screened, masker)
        folder = batch.write_results(run, shown, masker, role)
        if as_json:
            body = json.loads(batch.results_json(run, shown)) | {
                "recorded": recorded,
                "results": folder.as_posix(),
            }
            text = json.dumps(body, indent=2, sort_keys=True, ensure_ascii=False)
        else:
            lines = batch.summary_lines(run, shown)
            lines.append(f"Results: {folder.as_posix()}/results.csv and results.json")
            lines.append("Batch recorded." if recorded else "Batch already on record, unchanged.")
            text = "\n".join(lines)
        text = guarded(text, masker, "batch summary", role)
    except (AuditChainError, PermissionError, RenderWithheld) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(text)
    if not as_json:
        typer.echo(audit_head(log))

    counts = run.counts()
    if counts["FAILED"] or counts["REFUSED"]:
        raise typer.Exit(code=1)
    if counts["NEEDS_PICK"]:
        raise typer.Exit(code=EXIT_NEEDS_PICK)
