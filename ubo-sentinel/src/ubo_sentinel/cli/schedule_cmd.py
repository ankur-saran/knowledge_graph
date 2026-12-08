"""`ubo schedule`: install, show or remove the daily `ubo refresh --monitor` (engineer)."""

from pathlib import Path
from typing import Annotated

import typer

from ubo_sentinel import schedule
from ubo_sentinel.cli.app import app, require_role

schedule_app = typer.Typer(
    help="The daily refresh and monitor, run by the operating system's scheduler.",
    no_args_is_help=True,
)
app.add_typer(schedule_app, name="schedule")


def _fail(exc: Exception, code: int = 1) -> typer.Exit:
    typer.echo(str(exc), err=True)
    return typer.Exit(code=code)


@schedule_app.command()
def install(
    daily: Annotated[str, typer.Option("--daily", help="The time of day, HH:MM (24-hour).")],
    role: Annotated[str, typer.Option("--role")] = "engineer",
) -> None:
    """Run `ubo refresh --monitor --role engineer` every day at a time, from this repository."""
    require_role(role, "schedule-install")
    repo = Path.cwd().resolve()
    if not (repo / "ontology" / "ontology.yaml").exists():
        typer.echo("Run `ubo schedule install` from the repository root.", err=True)
        raise typer.Exit(code=2)
    try:
        lines = schedule.install(daily, schedule.Job(repo, schedule.ubo_executable()))
    except ValueError as exc:
        raise _fail(exc, code=2) from exc
    except schedule.ScheduleError as exc:
        raise _fail(exc) from exc
    for line in lines:
        typer.echo(line)
    typer.echo(
        f"Each run writes var/logs/<date>.json; set {schedule.NOTIFY_ENV_VAR} (in the"
        " environment the scheduler starts the job with) to be told."
    )


@schedule_app.command()
def show(role: Annotated[str, typer.Option("--role")] = "engineer") -> None:
    """Show the daily job, as the scheduler holds it."""
    require_role(role, "schedule-show")
    try:
        lines = schedule.show()
    except schedule.ScheduleError as exc:
        raise _fail(exc) from exc
    if lines is None:
        typer.echo("No daily job is scheduled.")
        return
    for line in lines:
        typer.echo(line)


@schedule_app.command()
def remove(role: Annotated[str, typer.Option("--role")] = "engineer") -> None:
    """Remove the daily job."""
    require_role(role, "schedule-remove")
    try:
        removed = schedule.remove()
    except schedule.ScheduleError as exc:
        raise _fail(exc) from exc
    typer.echo("Daily job removed." if removed else "No daily job was scheduled.")
