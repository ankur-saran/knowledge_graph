"""The daily cycle (Step 24): the scheduled job, its run log and the notice. No scheduler is
touched: every call to `schtasks` or `crontab` goes to a fake."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import pytest
from e2e import cli

from ubo_sentinel import schedule

JOB = schedule.Job(Path("C:/work/ubo-sentinel"), Path("C:/work/ubo-sentinel/.venv/Scripts/ubo.exe"))


class FakeScheduler:
    """`schtasks` and `crontab` as a test sees them: each call kept, each answer scripted."""

    def __init__(self, crontab=None, task=None, fail=()):
        self.calls = []
        self.crontab = crontab
        self.task = task
        self.fail = set(fail)

    def __call__(self, args, stdin):
        self.calls.append((args, stdin))
        verb = args[1] if args[0] == "schtasks" else args[-1]
        if verb in self.fail:
            return 1, "refused"
        if args[0] == "schtasks":
            if verb == "/Create":
                self.task = args[args.index("/TR") + 1]
                return 0, "SUCCESS"
            if verb == "/Query":
                if self.task is None:
                    return 1, "ERROR: The system cannot find the file specified."
                return 0, (
                    f"Folder: \\\nTaskName:      \\{schedule.TASK_NAME}\n"
                    f"Next Run Time: 09/12/2026 06:30:00\nStatus:        Ready\n"
                    f"Task To Run:   {self.task}\nComment:       N/A\n"
                )
            self.task = None
            return 0, "SUCCESS"
        if verb == "-l":
            if self.crontab is None:
                return 1, "no crontab for someone"
            return 0, self.crontab
        self.crontab = stdin
        return 0, ""


def test_a_time_of_day_is_read_on_a_24_hour_clock():
    assert schedule.parse_time("6:30") == "06:30"
    assert schedule.parse_time(" 23:59 ") == "23:59"
    for text in ("24:00", "12:60", "noon", "1230", "12:5"):
        with pytest.raises(ValueError, match="HH:MM"):
            schedule.parse_time(text)


def test_on_windows_one_task_runs_the_refresh_and_monitor_from_the_repository():
    fake = FakeScheduler()
    lines = schedule.install("6:30", JOB, fake, platform="nt")
    args, _ = fake.calls[0]
    assert args[:4] == ["schtasks", "/Create", "/TN", schedule.TASK_NAME]
    assert args[args.index("/SC") + 1] == "DAILY" and args[args.index("/ST") + 1] == "06:30"
    assert "/F" in args  # installed again, it replaces the task
    command = args[args.index("/TR") + 1]
    assert command.startswith(f'cmd /c cd /d "{JOB.repo}" && "{JOB.ubo}"')
    assert command.endswith("refresh --monitor --role engineer")
    assert lines[0] == f"Task {schedule.TASK_NAME}: daily at 06:30"

    shown = schedule.show(fake, platform="nt")
    assert any(line.startswith("Next Run Time") for line in shown)
    assert not any(line.startswith("Comment") for line in shown)
    assert schedule.remove(fake, platform="nt") is True
    assert fake.calls[-1][0] == ["schtasks", "/Delete", "/TN", schedule.TASK_NAME, "/F"]
    assert schedule.show(fake, platform="nt") is None
    assert schedule.remove(fake, platform="nt") is False


def test_a_task_scheduler_refusal_or_a_long_path_is_an_error():
    with pytest.raises(schedule.ScheduleError, match="refused"):
        schedule.install("06:30", JOB, FakeScheduler(fail={"/Create"}), platform="nt")
    deep = schedule.Job(Path("C:/" + "d" * 200), JOB.ubo)
    with pytest.raises(schedule.ScheduleError, match="characters"):
        schedule.install("06:30", deep, FakeScheduler(), platform="nt")
    fake = FakeScheduler(task="x", fail={"/Delete"})
    with pytest.raises(schedule.ScheduleError, match="could not remove"):
        schedule.remove(fake, platform="nt")


def test_elsewhere_one_marked_cron_line_replaces_its_own_and_keeps_the_rest():
    other = "0 1 * * * backup.sh\n"
    fake = FakeScheduler(crontab=other + f"5 5 * * * old {schedule.CRON_MARKER}\n")
    lines = schedule.install("06:30", JOB, fake, platform="posix")
    table = fake.crontab.splitlines()
    assert table[0] == "0 1 * * * backup.sh" and len(table) == 2
    assert table[1].startswith("30 6 * * * cd ")
    assert table[1].endswith(f"refresh --monitor --role engineer {schedule.CRON_MARKER}")
    assert lines[1].strip() == table[1]
    assert schedule.show(fake, platform="posix") == [table[1]]
    assert schedule.remove(fake, platform="posix") is True
    assert fake.crontab == other
    assert schedule.show(fake, platform="posix") is None
    assert schedule.remove(fake, platform="posix") is False


def test_a_user_with_no_crontab_gets_one_and_a_refusal_is_an_error():
    fake = FakeScheduler(crontab=None)
    schedule.install("00:05", JOB, fake, platform="posix")
    assert fake.crontab.startswith("5 0 * * * ")
    with pytest.raises(schedule.ScheduleError, match="crontab refused"):
        schedule.install("00:05", JOB, FakeScheduler(fail={"-"}), platform="posix")
    refuses_removal = FakeScheduler(crontab=fake.crontab, fail={"-"})
    with pytest.raises(schedule.ScheduleError, match="crontab refused"):
        schedule.remove(refuses_removal, platform="posix")


def test_a_path_with_spaces_is_quoted_in_the_cron_line():
    job = schedule.Job(
        PurePosixPath("/srv/ubo sentinel"), PurePosixPath("/srv/ubo sentinel/.venv/bin/ubo")
    )
    assert "cd '/srv/ubo sentinel' && '/srv/ubo sentinel/.venv/bin/ubo' refresh" in job.cron_line(
        "06:30"
    )


def test_the_ubo_entry_point_is_found_beside_the_interpreter_or_on_the_path(monkeypatch, tmp_path):
    found = schedule.ubo_executable()
    assert found.exists() and found.stem == "ubo"
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python"))
    monkeypatch.setattr(schedule.shutil, "which", lambda name: None)
    with pytest.raises(schedule.ScheduleError, match="Cannot find"):
        schedule.ubo_executable()


def test_a_command_that_cannot_start_is_a_schedule_error():
    with pytest.raises(schedule.ScheduleError, match="Cannot run"):
        schedule.run_command(["no-such-command-ubo-sentinel"])
    code, output = schedule.run_command([sys.executable, "-c", "print('ok')"])
    assert (code, output.strip()) == (0, "ok")


# --- the run log and the notice -------------------------------------------------------------


def test_each_run_writes_its_day_s_log(tmp_path):
    at = datetime(2026, 12, 8, 6, 30, tzinfo=UTC)
    path = schedule.write_run_log({"status": "ok", "counts": {"entities": 3}}, tmp_path, at)
    assert path == tmp_path / "logs" / "2026-12-08.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "counts": {"entities": 3},
        "finished_at": "2026-12-08T06:30:00+00:00",
        "status": "ok",
    }
    # A second run on the day replaces it.
    schedule.write_run_log({"status": "refused"}, tmp_path, at)
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "refused"


def test_the_notice_runs_the_command_with_the_log_s_path(tmp_path):
    calls = []

    def runner(args, stdin):
        calls.append(args)
        return (0, "") if len(calls) == 1 else (2, "")

    log = tmp_path / "2026-12-08.json"
    assert schedule.notify(log, {}, runner) is None
    command = f'"{tmp_path / "my notifier.exe"}" --quiet'
    assert schedule.notify(log, {schedule.NOTIFY_ENV_VAR: command}, runner) == "Notify: sent."
    assert calls[0] == [str(tmp_path / "my notifier.exe"), "--quiet", str(log)]
    assert "exited 2" in schedule.notify(log, {schedule.NOTIFY_ENV_VAR: "notify"}, runner)


def test_a_notice_that_cannot_run_is_reported_and_nothing_else(tmp_path):
    def missing(args, stdin):
        raise schedule.ScheduleError("Cannot run notify: not found")

    line = schedule.notify(tmp_path / "x.json", {schedule.NOTIFY_ENV_VAR: "notify"}, missing)
    assert line.startswith("Notify: not run")


# --- the command ------------------------------------------------------------------------------


@pytest.fixture
def fake_scheduler(monkeypatch):
    fake = FakeScheduler()
    monkeypatch.setattr(schedule, "run_command", fake)
    return fake


def test_the_schedule_commands_install_show_and_remove_for_an_engineer(fake_scheduler):
    assert "No daily job is scheduled." in cli("schedule", "show").output
    installed = cli("schedule", "install", "--daily", "07:15")
    assert installed.exit_code == 0, installed.output
    assert "daily at 07:15" in installed.output and schedule.NOTIFY_ENV_VAR in installed.output
    shown = cli("schedule", "show")
    assert shown.exit_code == 0 and "refresh --monitor --role engineer" in shown.output
    assert "Daily job removed." in cli("schedule", "remove").output
    assert "No daily job was scheduled." in cli("schedule", "remove").output
    bad = cli("schedule", "install", "--daily", "7pm")
    assert bad.exit_code == 2 and "HH:MM" in bad.output
    for role in ("analyst", "reviewer", "auditor"):
        refused = cli("schedule", "show", "--role", role)
        assert refused.exit_code == 1 and "is not permitted" in refused.output


def test_a_scheduler_that_refuses_is_reported(fake_scheduler):
    fake_scheduler.fail = {"/Create", "-", "/Query", "-l"}
    result = cli("schedule", "install", "--daily", "07:15")
    assert result.exit_code == 1 and "refused" in result.output
