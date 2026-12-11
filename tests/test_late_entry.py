"""Late-entry alert: a book row added after its start time has passed."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import screenshot_runner as sr
from fakes import FakeDrive

UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
SHEET = "SHEET_L"
NOW = datetime(2026, 12, 1, 12, 30, tzinfo=UTC)  # 12:30 UTC
ALL_HOURS = set(range(24))


def make_job(hours_ago, sheet_id=SHEET, stop_days=5):
    start = (NOW - timedelta(hours=hours_ago)).replace(minute=0)
    return {"row": 2, "sheet_id": sheet_id, "start": start, "stop": start + timedelta(days=stop_days),
            "tz": UTC, "tz_str": "UTC"}


@pytest.fixture
def world(monkeypatch):
    drive = FakeDrive()
    f = drive.files()
    folder = "application/vnd.google-apps.folder"
    markers = f.add(sr.MARKERS_FOLDER, "root", folder)
    book = f.add("Late Book", "root", folder)
    sent = []
    monkeypatch.setattr(sr, "notify_slack", lambda text: sent.append(text) or True)
    return drive, markers, book, sent


def check(world, job, run_hours=ALL_HOURS, now=NOW):
    drive, markers, book, _ = world
    sr.check_late_entry(drive, markers, book, job, "Late Book", now.astimezone(job["tz"]), run_hours)


def marker_names(drive):
    return [x["name"] for x in drive.files().files.values() if x["name"].startswith("lateentry_")]


def test_late_entry_alerts_once_naming_book_and_hours(world):
    drive, _, _, sent = world
    check(world, make_job(hours_ago=6))
    assert len(sent) == 1
    assert "Late Book" in sent[0] and "6 h" in sent[0] and "cannot be recovered" in sent[0]
    check(world, make_job(hours_ago=6), now=NOW + timedelta(hours=1))
    assert len(sent) == 1  # marker stops repeats
    assert marker_names(drive) == [sr.late_entry_marker_name(SHEET, make_job(6)["start"])]


def test_on_time_entry_writes_marker_but_never_alerts(world):
    drive, _, _, sent = world
    check(world, make_job(hours_ago=0))
    assert sent == [] and len(marker_names(drive)) == 1
    check(world, make_job(hours_ago=0), now=NOW + timedelta(hours=3))  # marker exists: skipped
    assert sent == []


def test_one_missed_run_is_routine_two_is_not(world):
    # start 11:00, now 12:30: only the 11:xx run was missed = 1
    check(world, make_job(hours_ago=1))
    assert world[3] == []
    # start 10:00: the 10:xx and 11:xx runs were missed = 2 -> alert (boundary)
    check(world, make_job(hours_ago=2, sheet_id="OTHER"))
    assert len(world[3]) == 1


def test_sparse_run_hours_do_not_false_alarm(world):
    # runs only at 09 and 19: start 10:00, now 12:30 - no run was ever due, nothing lost
    check(world, make_job(hours_ago=2), run_hours={9, 19})
    assert world[3] == []


def test_window_already_dispatched_before_marker_is_not_a_late_entry(world):
    # an earlier marker write failed; screenshots exist since start -> silent, marker repaired
    drive, _, book, sent = world
    job = make_job(hours_ago=6)
    drive.files().add("20261201-070000_x.png", book, created=job["start"] + timedelta(hours=1))
    check(world, job)
    assert sent == [] and len(marker_names(drive)) == 1


def test_new_window_for_reused_sheet_is_checked_afresh(world):
    check(world, make_job(hours_ago=6))
    later = NOW + timedelta(days=10)
    start2 = (later - timedelta(hours=5)).replace(minute=0)
    job2 = {"row": 2, "sheet_id": SHEET, "start": start2, "stop": start2 + timedelta(days=5),
            "tz": UTC, "tz_str": "UTC"}
    check(world, job2, now=later)
    assert len(world[3]) == 2


def test_drive_read_error_still_alerts_and_never_raises(world, monkeypatch):
    monkeypatch.setattr(sr, "find_file_by_name", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("drive down")))
    check(world, make_job(hours_ago=6))
    assert len(world[3]) == 1


def test_drive_read_error_on_time_is_silent(world, monkeypatch):
    monkeypatch.setattr(sr, "find_file_by_name", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("drive down")))
    check(world, make_job(hours_ago=0))
    assert world[3] == []


def test_marker_write_failure_only_warns(world, monkeypatch, capsys):
    monkeypatch.setattr(sr, "write_marker", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no write")))
    check(world, make_job(hours_ago=6))
    assert len(world[3]) == 1 and "::warning::" in capsys.readouterr().out


def test_failed_slack_post_leaves_no_marker_so_next_dispatch_retries(world, monkeypatch):
    monkeypatch.setattr(sr, "notify_slack", lambda text: False)
    check(world, make_job(hours_ago=6))
    assert marker_names(world[0]) == []


def test_missed_runs_rounds_to_the_jobs_local_hour_not_utc():
    """Asia/Kolkata is UTC+5:30, so rounding "start" up to the next whole
    UTC hour lands at :30 past the local hour, not :00 - that would count a
    run-hour that hasn't actually happened yet. The rounding must use the
    job's own local hour boundary, the same way expected_runs already does,
    not a UTC one."""
    job = {"row": 2, "sheet_id": SHEET, "start": datetime(2026, 12, 1, 11, 30, tzinfo=IST),
           "stop": datetime(2026, 12, 6, 11, 30, tzinfo=IST), "tz": IST, "tz_str": "Asia/Kolkata"}
    now = datetime(2026, 12, 1, 13, 10, tzinfo=IST)  # only the 12:00 IST run-hour has passed
    assert sr.missed_runs(job, ALL_HOURS, now) == 1


def test_dispatch_calls_the_check(monkeypatch, tmp_path):
    import test_digest as td
    td.dispatch_world(monkeypatch, tmp_path)
    monkeypatch.setattr(sr, "post_daily_digest", lambda *a, **k: None)
    monkeypatch.setattr(sr, "post_still_not_found", lambda *a, **k: None)
    sent = []
    monkeypatch.setattr(sr, "notify_slack", lambda text: sent.append(text) or True)
    sr.cmd_dispatch()  # that world's job started in year 2000
    assert any("cannot be recovered" in s for s in sent)
