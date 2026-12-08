"""The daily cycle (Step 24): a scheduled `ubo refresh --monitor`, its run log and a notice.

`ubo schedule install --daily HH:MM` writes one job that runs, from the
repository root, `ubo refresh --monitor --role engineer`: on Windows a Task
Scheduler task (`schtasks`), elsewhere a line in the user's crontab, marked so
that `show` and `remove` find it again. Nothing here opens the network: the
refresh's download is the only thing that does.

Each `ubo refresh --monitor` writes `<UBO_VAR>/logs/<date>.json`: counts, ids
and statuses only, never a name. When `UBO_NOTIFY_CMD` is set, it is run with
that file's path as its last argument (a local command; no channel is added).
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ubo_sentinel.audit.log import var_dir

TASK_NAME = "ubo-sentinel-daily-refresh"
# Marks the crontab line this tool owns.
CRON_MARKER = f"# {TASK_NAME}"
JOB_ARGS = ("refresh", "--monitor", "--role", "engineer")
NOTIFY_ENV_VAR = "UBO_NOTIFY_CMD"
# `schtasks /TR` takes at most this many characters.
SCHTASKS_TR_LIMIT = 261

# Runs a command and returns (exit code, output). Tests pass a fake.
Runner = Callable[[list[str], str | None], tuple[int, str]]


class ScheduleError(RuntimeError):
    """The job cannot be written, read or removed as asked."""


def run_command(args: list[str], stdin: str | None = None) -> tuple[int, str]:
    try:
        done = subprocess.run(
            args, input=stdin, capture_output=True, text=True, check=False, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScheduleError(f"Cannot run {args[0]}: {exc}") from exc
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def parse_time(text: str) -> str:
    """`HH:MM` on a 24-hour clock, zero-padded; raises `ValueError` otherwise."""
    found = re.fullmatch(r"(\d{1,2}):(\d{2})", text.strip())
    if found is None or int(found[1]) > 23 or int(found[2]) > 59:
        raise ValueError(f"'{text}' is not a time of day, HH:MM (24-hour clock).")
    return f"{int(found[1]):02d}:{found[2]}"


def ubo_executable() -> Path:
    """The `ubo` entry point of this environment: beside the interpreter, else on PATH."""
    name = "ubo.exe" if os.name == "nt" else "ubo"
    beside = Path(sys.executable).parent / name
    if beside.exists():
        return beside
    found = shutil.which("ubo")
    if found is None:
        raise ScheduleError("Cannot find the `ubo` command to schedule: install the package.")
    return Path(found)


@dataclass(frozen=True)
class Job:
    """What the scheduled job runs: the command, from the repository root."""

    repo: Path
    ubo: Path

    def windows_command(self) -> str:
        return f'cmd /c cd /d "{self.repo}" && "{self.ubo}" {" ".join(JOB_ARGS)}'

    def cron_line(self, at: str) -> str:
        hour, minute = at.split(":")
        command = f"cd {shlex.quote(str(self.repo))} && {shlex.quote(str(self.ubo))}"
        return f"{int(minute)} {int(hour)} * * * {command} {' '.join(JOB_ARGS)} {CRON_MARKER}"


def _on_windows(platform: str | None) -> bool:
    return (platform or os.name) == "nt"


def install(
    at: str, job: Job, runner: Runner | None = None, platform: str | None = None
) -> list[str]:
    """Write the daily job, replacing one this tool wrote before. Returns lines to show."""
    runner = runner or run_command
    at = parse_time(at)
    if _on_windows(platform):
        command = job.windows_command()
        if len(command) > SCHTASKS_TR_LIMIT:
            raise ScheduleError(
                f"The task's command is {len(command)} characters; Task Scheduler takes"
                f" {SCHTASKS_TR_LIMIT}. Move the repository to a shorter path."
            )
        code, output = runner(
            ["schtasks", "/Create", "/TN", TASK_NAME, "/TR", command, "/SC", "DAILY",
             "/ST", at, "/F"],
            None,
        )  # fmt: skip
        if code != 0:
            raise ScheduleError(f"schtasks refused the task: {output.strip()}")
        return [f"Task {TASK_NAME}: daily at {at}", f"  runs: {command}"]
    kept = _crontab_without_job(runner)
    line = job.cron_line(at)
    code, output = runner(["crontab", "-"], "".join(f"{entry}\n" for entry in [*kept, line]))
    if code != 0:
        raise ScheduleError(f"crontab refused the line: {output.strip()}")
    return [f"Cron job {TASK_NAME}: daily at {at}", f"  {line}"]


def show(runner: Runner | None = None, platform: str | None = None) -> list[str] | None:
    """The job as the scheduler holds it, or None when there is none."""
    runner = runner or run_command
    if _on_windows(platform):
        code, output = runner(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST", "/V"], None)
        if code != 0:
            return None
        wanted = ("TaskName", "Next Run Time", "Status", "Last Run Time", "Last Result",
                  "Task To Run", "Start Time", "Schedule Type")  # fmt: skip
        return [
            line.strip() for line in output.splitlines() if line.split(":", 1)[0].strip() in wanted
        ]
    lines = [line for line in _crontab(runner) if line.endswith(CRON_MARKER)]
    return lines or None


def remove(runner: Runner | None = None, platform: str | None = None) -> bool:
    """Remove the job. False when there was none."""
    runner = runner or run_command
    if _on_windows(platform):
        if show(runner, platform) is None:
            return False
        code, output = runner(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], None)
        if code != 0:
            raise ScheduleError(f"schtasks could not remove the task: {output.strip()}")
        return True
    lines = _crontab(runner)
    kept = [line for line in lines if not line.endswith(CRON_MARKER)]
    if kept == lines:
        return False
    code, output = runner(["crontab", "-"], "".join(f"{line}\n" for line in kept))
    if code != 0:
        raise ScheduleError(f"crontab refused the change: {output.strip()}")
    return True


def _crontab(runner: Runner) -> list[str]:
    code, output = runner(["crontab", "-l"], None)
    # `crontab -l` exits 1 with "no crontab for <user>" when there is none.
    return output.splitlines() if code == 0 else []


def _crontab_without_job(runner: Runner) -> list[str]:
    return [line for line in _crontab(runner) if not line.endswith(CRON_MARKER)]


# --- each run's log and notice ------------------------------------------------------------


def write_run_log(
    summary: Mapping[str, Any], root: Path | None = None, now: datetime | None = None
) -> Path:
    """`<UBO_VAR>/logs/<date>.json`: one per day, the last run's. Counts and ids only."""
    now = now or datetime.now(UTC)
    folder = (var_dir() if root is None else root) / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{now.date().isoformat()}.json"
    body = {"finished_at": now.isoformat(), **summary}
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    temporary.replace(path)
    return path


def notify(
    path: Path, env: Mapping[str, str] | None = None, runner: Runner | None = None
) -> str | None:
    """Run `UBO_NOTIFY_CMD` with the run log's path. A line to show, or None when unset.

    A notice that fails is reported and changes nothing else: the run log stands.
    """
    runner = runner or run_command
    command = (os.environ if env is None else env).get(NOTIFY_ENV_VAR, "").strip()
    if not command:
        return None
    try:
        args = shlex.split(command, posix=os.name != "nt")
        # Not POSIX, shlex keeps a quoted word's quotes (a path with spaces).
        args = [a[1:-1] if len(a) > 1 and a[0] == a[-1] == '"' else a for a in args]
    except ValueError as exc:
        return f"Notify: {NOTIFY_ENV_VAR} cannot be read ({exc}); not run."
    try:
        code, _ = runner([*args, str(path)], None)
    except ScheduleError as exc:
        return f"Notify: not run ({exc})."
    return "Notify: sent." if code == 0 else f"Notify: the command exited {code}."
