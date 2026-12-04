"""Daily Slack digest: how many screenshots each active book got in 24 h."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import screenshot_runner as sr
from fakes import FakeDrive, FakeSheets

UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
FOLDER = "root"
SHEET = "SHEET_A"
# 09:30 IST on 25 Nov 2026
NOW = datetime(2026, 11, 25, 4, 0, tzinfo=UTC)
HEADER = ["Category", "URL", "Country", "Keyword"]


def make_job(start="2026-11-01 10:00", stop="2026-12-30 20:00", sheet_id=SHEET):
    tz = IST
    return {
        "row": 2,
        "sheet_id": sheet_id,
        "start": datetime.strptime(start, "%Y-%m-%d %H:%M").replace(tzinfo=tz),
        "stop": datetime.strptime(stop, "%Y-%m-%d %H:%M").replace(tzinfo=tz),
        "tz": tz,
        "tz_str": "Asia/Kolkata",
    }


def make_world(n_rows=3, title="Fake Book"):
    drive = FakeDrive()
    f = drive.files()
    folder = "application/vnd.google-apps.folder"
    book = f.add(title, FOLDER, folder)
    f.add("Fake Book filtered", FOLDER, folder)
    markers = f.add(sr.MARKERS_FOLDER, FOLDER, folder)
    rows = [HEADER] + [["Fiction", f"https://x/{i}", "US", f"kw{i}"] for i in range(n_rows)]
    sheets = FakeSheets({(SHEET, "A:D"): rows}, {SHEET: title})
    return drive, sheets, book, markers


@pytest.fixture
def slack(monkeypatch):
    sent = []
    monkeypatch.setattr(sr, "notify_slack", lambda text: sent.append(text) or True)
    return sent


def add_shots(drive, folder, n, age_h):
    for i in range(n):
        drive.files().add(f"20261125-0{i}0000_a_us_kw{i}_abc123.png", folder,
                          created=NOW - timedelta(hours=age_h))


def run(drive, sheets, jobs, now=NOW, run_hours=(9, 19)):
    return sr.post_daily_digest(drive, sheets, FOLDER, jobs, list(run_hours), now)


def book_line(drive, sheets, markers, job, now=NOW, run_hours=(9, 19)):
    """One book's (notable, line, warnings, minimal) - the content a single
    job would contribute to the digest, independent of whether the day as a
    whole ends up notable enough to actually send a Slack message."""
    since = now - timedelta(hours=24)
    return sr._digest_book_line(drive, sheets, FOLDER, markers, job, list(run_hours), now, since)


def test_digest_reports_count_per_book(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 4, age_h=2)    # inside 24 h; same names may repeat
    add_shots(drive, book, 3, age_h=26)   # older: not counted
    notable, line, warnings, minimal = book_line(drive, sheets, markers, make_job())
    assert notable is False and warnings == []
    assert "Fake Book: 4 screenshots saved in the last 24 h" in line
    assert "expected" not in line
    assert "NO screenshots" not in line
    assert minimal == "*Fake Book*: all okay, 4 screenshots saved in the last 24 h."


def test_digest_counts_repeated_captures_of_the_same_row(slack):
    drive, sheets, book, markers = make_world(n_rows=1)
    f = drive.files()
    f.add("20261124-190000_a_us_kw0_abc123.png", book, created=NOW - timedelta(hours=9))
    f.add("20261125-090000_a_us_kw0_abc123.png", book, created=NOW - timedelta(hours=1))
    _, line, _, _ = book_line(drive, sheets, markers, make_job())
    assert "2 screenshots saved" in line


def test_zero_screenshots_after_48_hours_is_flagged(slack):
    drive, sheets, _, _ = make_world()
    run(drive, sheets, [make_job()])
    assert ":warning:" in slack[0] and "NO screenshots yet" in slack[0]


def test_zero_screenshots_in_first_48_hours_is_not_flagged(slack):
    drive, sheets, _, markers = make_world()
    start = (NOW.astimezone(IST) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
    notable, line, _, _ = book_line(drive, sheets, markers, make_job(start=start))
    assert notable is False
    assert "0 screenshots saved" in line
    assert "NO screenshots" not in line and ":warning:" not in line


def test_only_books_in_their_window_are_listed(slack):
    drive, sheets, _, _ = make_world()
    run(drive, sheets, [make_job(), make_job(start="2026-01-01 10:00", stop="2026-02-01 10:00", sheet_id="OLD")])
    assert len(slack) == 1 and slack[0].count("screenshots saved") == 1


def test_nothing_posted_when_no_book_is_in_window(slack):
    drive, sheets, _, markers = make_world()
    assert run(drive, sheets, [make_job(start="2026-01-01 10:00", stop="2026-02-01 10:00")]) is False
    assert slack == []
    assert drive.files().calls == []  # no Drive traffic at all


def test_nothing_posted_before_nine_ist(slack):
    drive, sheets, _, _ = make_world()
    early = datetime(2026, 11, 25, 3, 20, tzinfo=UTC)  # 08:50 IST
    assert run(drive, sheets, [make_job()], now=early) is False
    assert slack == []


def test_posted_once_per_day_with_marker(slack):
    drive, sheets, _, markers = make_world()
    assert run(drive, sheets, [make_job()]) is True
    names = [f["name"] for f in drive.files().files.values() if markers in f["parents"]]
    assert names == ["digest_20261125"]
    assert run(drive, sheets, [make_job()], now=NOW + timedelta(hours=3)) is False
    assert len(slack) == 1
    assert run(drive, sheets, [make_job()], now=NOW + timedelta(days=1)) is True
    assert len(slack) == 2


def test_marker_write_failure_only_warns(slack, capsys):
    drive, sheets, _, _ = make_world()
    drive.files().create_failures = [RuntimeError("drive down")]
    assert run(drive, sheets, [make_job()]) is True
    assert len(slack) == 1
    assert "::warning::" in capsys.readouterr().out


def test_failed_slack_post_leaves_no_marker_so_next_trigger_retries(monkeypatch):
    drive, sheets, _, markers = make_world()
    monkeypatch.setattr(sr, "notify_slack", lambda text: False)
    assert run(drive, sheets, [make_job()]) is False
    assert not [f for f in drive.files().files.values() if f["name"].startswith("digest_")]


def test_expected_count_ignores_run_hours_outside_window(slack):
    drive, sheets, _, markers = make_world(n_rows=3)
    # window opened at 09:15 IST today: the 09:00 run did not belong to it, nor did yesterday's
    notable, line, _, _ = book_line(drive, sheets, markers, make_job(start="2026-11-25 09:15"))
    assert notable is False
    assert "NO screenshots" not in line and ":warning:" not in line  # no finished run belonged to the window


def test_current_hour_run_is_not_expected_and_zero_saved_warns(slack):
    drive, sheets, _, _ = make_world(n_rows=3)
    now = datetime(2026, 11, 25, 4, 5, tzinfo=UTC)  # 09:35 IST
    run(drive, sheets, [make_job(start="2026-11-22 20:00")], now=now)  # past the 48 h grace
    assert "NO screenshots yet" in slack[0]


def test_healthy_new_book_with_no_finished_run_hour_is_not_flagged(slack):
    drive, sheets, _, markers = make_world(n_rows=3)
    now = datetime(2026, 11, 25, 4, 5, tzinfo=UTC)  # 09:35 IST
    notable, line, _, _ = book_line(drive, sheets, markers, make_job(start="2026-11-25 05:00"),
                                    now=now, run_hours=(10, 16, 22))
    assert notable is False
    assert "0 screenshots saved in the last 24 h" in line and "expected" not in line
    assert "NO screenshots" not in line and ":warning:" not in line


def test_expected_runs_only_counts_hours_before_the_current_one():
    job = make_job(start="2026-11-01 10:00")
    now = datetime(2026, 11, 25, 4, 5, tzinfo=UTC)  # 09:35 IST
    assert sr.expected_runs(job, [9], now) == 0
    assert sr.expected_runs(job, [9, 19], now) == 1


def test_one_unreadable_book_does_not_stop_the_others(slack, monkeypatch):
    drive, sheets, book, markers = make_world(n_rows=2, title="Good Book")
    bad = make_job(sheet_id="BAD")
    real = sr.get_sheet_title

    def title(svc, sid):
        if sid == "BAD":
            raise RuntimeError("sheet gone")
        return real(svc, sid)

    monkeypatch.setattr(sr, "get_sheet_title", title)
    add_shots(drive, book, 2, age_h=2)
    assert run(drive, sheets, [bad, make_job()]) is True
    assert len(slack) == 1
    assert "could not check" in slack[0]
    # Good Book is healthy: just the bold one-liner, no detail, since the
    # message is only going out at all because of the other (bad) book.
    assert "*Good Book*: all okay, 2 screenshots saved in the last 24 h." in slack[0]
    assert [f for f in drive.files().files.values() if f["name"] == "digest_20261125"]


def test_book_failing_after_its_title_is_listed_as_could_not_check(slack, monkeypatch):
    drive, sheets, book, _ = make_world(n_rows=2, title="Good Book")
    sheets._s._values._ranges[("BAD", "A:D")] = [HEADER]
    sheets._s._titles["BAD"] = "Broken Book"
    real = sr.files_since

    def flaky(svc, folder_id, since):
        if folder_id is None or svc.files().files.get(folder_id, {}).get("name") == "Broken Book":
            raise RuntimeError("drive hiccup")
        return real(svc, folder_id, since)

    drive.files().add("Broken Book", FOLDER, "application/vnd.google-apps.folder")
    monkeypatch.setattr(sr, "files_since", flaky)
    assert run(drive, sheets, [make_job(sheet_id="BAD"), make_job()]) is True
    assert "Broken Book: could not check" in slack[0]
    assert "Good Book:" in slack[0] and "drive hiccup" not in slack[0]


def test_never_dispatched_book_creates_no_drive_folder(slack):
    drive, sheets, _, _ = make_world(title="Fresh Book")
    drive.files().files = {k: v for k, v in drive.files().files.items() if v["name"] != "Fresh Book"}
    run(drive, sheets, [make_job()])
    assert "Fresh Book" not in {f["name"] for f in drive.files().files.values()}
    assert not [c for c in drive.files().calls if c[0] == "create" and c[1]["name"] == "Fresh Book"]
    assert "Fresh Book: 0 screenshots saved" in slack[0]
    assert "NO screenshots yet" in slack[0]  # same warning rules as any book with nothing saved


def test_digest_stops_checking_books_after_its_deadline(slack):
    drive, sheets, book, _ = make_world(n_rows=1, title="Fake Book")
    add_shots(drive, book, 1, age_h=2)
    sheets._s._values._ranges[("B2", "A:D")] = [HEADER, ["Fiction", "https://x/1", "US", "kw1"]]
    sheets._s._titles["B2"] = "Second Book"
    ticks = iter([0, 10, 100, 100, 100, 100])
    assert sr.post_daily_digest(drive, sheets, FOLDER,
                                [make_job(), make_job(sheet_id="B2")], [9, 19], NOW,
                                max_seconds=90, clock=lambda: next(ticks)) is True
    # Fake Book is healthy: just the bold one-liner, no detail, since the
    # message is only going out at all because B2 hit the time limit.
    assert "*Fake Book*: all okay, 1 screenshots saved in the last 24 h." in slack[0]
    assert "sheet B2: skipped" in slack[0] and "Second Book" not in slack[0]


# ---------- a day with nothing worth a look posts nothing (owner, 4 Dec 2026) ----------

def test_all_okay_day_posts_nothing(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 3, age_h=2)
    for h in range(11):
        add_result(drive, markers, h, {"found": [1, 2, 3]})
    assert run(drive, sheets, [make_job()]) is False
    assert slack == []
    assert not [f for f in drive.files().files.values() if f["name"].startswith("digest_")]


def test_all_okay_day_keeps_checking_for_the_rest_of_the_day(slack):
    """No marker is written on an all-okay day, so a later run that same
    day still looks - a problem arriving at noon is not stuck until
    tomorrow just because the morning was quiet."""
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 3, age_h=2)
    assert run(drive, sheets, [make_job()]) is False
    add_result(drive, markers, 99, {"blocked": [1, 2, 3]})  # now every row is never read
    assert run(drive, sheets, [make_job()], now=NOW + timedelta(hours=3)) is True
    assert len(slack) == 1 and "page never read" in slack[0]


def test_mixed_day_posts_once_with_both_forms(slack):
    """One healthy book and one with a real warning, in the same digest:
    the healthy one gets the bold one-liner, the other its full detail -
    exactly one message, and the marker is written since it was sent."""
    drive, sheets, book, markers = make_world(n_rows=3, title="Healthy Book")
    add_shots(drive, book, 3, age_h=2)
    for h in range(11):
        add_result(drive, markers, h, {"found": [1, 2, 3]})
    sheets._s._values._ranges[("B2", "A:D")] = [HEADER, ["Fiction", "https://x/1", "US", "kw1"]]
    sheets._s._titles["B2"] = "Blocked Book"
    for h in range(11):
        add_result(drive, markers, h, {"blocked": [1]}, sheet="B2")
    assert run(drive, sheets, [make_job(), make_job(sheet_id="B2")]) is True
    assert len(slack) == 1
    assert "*Healthy Book*: all okay, 3 screenshots saved in the last 24 h." in slack[0]
    assert "Healthy Book: 3 screenshots" not in slack[0]  # not the full, unbolded form too
    assert "page never read" in slack[0] and "Blocked Book" in slack[0]
    assert [f for f in drive.files().files.values() if f["name"] == "digest_20261125"]


# ---------- wiring into dispatch ----------

def dispatch_world(monkeypatch, tmp_path):
    out = tmp_path / "gh_out"
    all_hours = ",".join(str(h) for h in range(24))
    sheets = FakeSheets(
        {
            ("ctl", "Jobs!A:D"): [["s", "a", "b", "c"],
                                  [SHEET, "2000-01-01 00:00", "2999-01-01 00:00", "UTC"]],
            ("ctl", "Settings!A:B"): [["k", "v"], ["run_hours", all_hours]],
            (SHEET, "A:D"): [HEADER, ["Fiction", "https://x/1", "US", "kw1"]],
        },
        {SHEET: "Fake Book"},
    )
    drive = FakeDrive()
    monkeypatch.setattr(sr, "get_credentials", lambda: object())
    monkeypatch.setattr(sr, "build", lambda name, *a, **k: sheets if name == "sheets" else drive)
    monkeypatch.setenv("CONTROL_SHEET_ID", "ctl")
    monkeypatch.setenv("DRIVE_FOLDER_ID", FOLDER)
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    return out


def test_outputs_are_complete_before_the_digest_runs(monkeypatch, tmp_path):
    out = dispatch_world(monkeypatch, tmp_path)
    seen = []
    monkeypatch.setattr(sr, "post_daily_digest",
                        lambda *a, **k: seen.append(out.read_text() if out.exists() else ""))
    sr.cmd_dispatch()
    assert len(seen) == 1
    assert "has_jobs=true" in seen[0] and "problems=false" in seen[0] and SHEET in seen[0]
    final = out.read_text()
    assert final.count("matrix=") == 1 and final.count("has_jobs=") == 1  # written once


def test_digest_failure_does_not_change_the_outputs(monkeypatch, tmp_path):
    out = dispatch_world(monkeypatch, tmp_path)
    monkeypatch.setattr(sr, "post_daily_digest", lambda *a, **k: None)
    sr.cmd_dispatch()
    baseline = out.read_text()
    out.unlink()
    monkeypatch.setattr(sr, "post_daily_digest", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    sr.cmd_dispatch()
    assert out.read_text() == baseline


def test_dispatch_survives_a_digest_failure_and_keeps_the_matrix(monkeypatch, tmp_path, capsys):
    out = tmp_path / "gh_out"
    all_hours = ",".join(str(h) for h in range(24))
    sheets = FakeSheets(
        {
            ("ctl", "Jobs!A:D"): [["s", "a", "b", "c"],
                                  [SHEET, "2000-01-01 00:00", "2999-01-01 00:00", "UTC"]],
            ("ctl", "Settings!A:B"): [["k", "v"], ["run_hours", all_hours]],
            (SHEET, "A:D"): [HEADER, ["Fiction", "https://x/1", "US", "kw1"]],
        },
        {SHEET: "Fake Book"},
    )
    drive = FakeDrive()
    monkeypatch.setattr(sr, "get_credentials", lambda: object())
    monkeypatch.setattr(sr, "build", lambda name, *a, **k: sheets if name == "sheets" else drive)
    monkeypatch.setenv("CONTROL_SHEET_ID", "ctl")
    monkeypatch.setenv("DRIVE_FOLDER_ID", FOLDER)
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise RuntimeError("digest exploded")

    monkeypatch.setattr(sr, "post_daily_digest", boom)
    sr.cmd_dispatch()
    assert calls == [1]
    text = out.read_text()
    assert "has_jobs=true" in text and SHEET in text
    assert "::warning::" in capsys.readouterr().out


# ---------- per-row results in the digest ----------

import json


def add_result(drive, markers, hour, rows, sheet=SHEET, age_h=2, start=0, end=20, raw=None):
    """One result file per run. rows maps outcome name -> row numbers."""
    data = {k: [] for k in ("found", "not_found", "blocked", "error", "skipped")}
    data.update(rows)
    drive.files().add(f"result_{sheet}_20261125T{hour:04d}Z_{start}-{end}_1700000000", markers,
                      "text/plain", created=NOW - timedelta(hours=age_h),
                      description=raw if raw is not None else json.dumps(data))


def digest_text(slack):
    assert len(slack) == 1
    return slack[0]


def test_digest_all_rows_healthy(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 3, age_h=2)
    for h in range(11):
        add_result(drive, markers, h, {"found": [1, 2, 3]})
    notable, line, warnings, minimal = book_line(drive, sheets, markers, make_job())
    assert notable is False and warnings == []
    assert "Fake Book: 3 screenshots saved in the last 24 h over 11 runs." in line
    assert "Not in the list" not in line and "Blocked" not in line and ":warning:" not in line
    assert minimal == "*Fake Book*: all okay, 3 screenshots saved in the last 24 h."


def test_digest_rows_not_in_the_list(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 1, age_h=2)
    for h in range(11):
        add_result(drive, markers, h, {"found": [1, 2], "not_found": [8, 9]})
    run(drive, sheets, [make_job()])
    text = digest_text(slack)
    assert "over 11 runs. Not in the list (all runs): rows 8, 9." in text
    assert ":warning:" not in text


def test_digest_row_blocked_some_runs_but_found_once(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 1, age_h=2)
    for h in range(11):
        if h < 4:
            add_result(drive, markers, h, {"found": [1], "blocked": [9]})
        elif h == 4:
            add_result(drive, markers, h, {"found": [1, 9]})
        else:
            add_result(drive, markers, h, {"found": [1], "error": [9]})
    run(drive, sheets, [make_job()])
    text = digest_text(slack)
    assert "Blocked at least once: row 9 (4 of 11 runs)." in text
    assert "page never read" not in text
    # its latest outcome is an error: the digest names it as still failing
    warn = [ln for ln in text.split("\n") if ln.startswith(":warning:")]
    assert warn == [":warning: Fake Book: still failing at the latest check: rows 9"]
    assert "Not in the list" not in text


def test_digest_row_blocked_in_every_run_and_never_read_warns(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 1, age_h=2)
    for h in range(11):
        add_result(drive, markers, h, {"found": [1], "blocked": [9]})
    run(drive, sheets, [make_job()])
    lines = digest_text(slack).split("\n")
    warn = [ln for ln in lines if ln.startswith(":warning:")]
    assert warn == [":warning: Fake Book: page never read (blocked in all 11 runs): rows 9"]


def test_digest_blocked_and_not_in_list_is_not_a_never_read_warning(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 1, age_h=2)
    add_result(drive, markers, 0, {"not_found": [8], "blocked": [8]})
    add_result(drive, markers, 1, {"not_found": [8]})
    run(drive, sheets, [make_job()])
    text = digest_text(slack)
    assert "page never read" not in text
    assert "Not in the list" in text and "Blocked at least once: row 8 (1 of 2 runs)." in text


def test_digest_ignores_malformed_result_files(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 2, age_h=2)
    add_result(drive, markers, 0, {"found": [1]})
    add_result(drive, markers, 1, {}, raw="not json")
    add_result(drive, markers, 2, {}, raw='{"found": "x"}')
    add_result(drive, markers, 3, {}, raw="[1, 2]")
    add_result(drive, markers, 4, {}, raw=None, sheet="OTHER")
    run(drive, sheets, [make_job()])
    assert "Fake Book: 2 screenshots saved in the last 24 h over 1 runs." in digest_text(slack)


def test_digest_ignores_result_files_older_than_24_hours(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 1, age_h=2)
    add_result(drive, markers, 0, {"blocked": [9]}, age_h=30)
    notable, line, _, _ = book_line(drive, sheets, markers, make_job())
    assert "over" not in line and "Fake Book: 1 screenshots saved in the last 24 h" in line


def test_digest_without_result_files_falls_back_and_never_says_expected(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 4, age_h=2)
    notable, line, _, _ = book_line(drive, sheets, markers, make_job())
    assert "Fake Book: 4 screenshots saved in the last 24 h" in line
    assert "expected" not in line.lower() and "over" not in line


def test_digest_no_expected_wording_in_any_case(slack):
    drive, sheets, _, markers = make_world(n_rows=3)
    add_result(drive, markers, 0, {"found": [1]})
    run(drive, sheets, [make_job()])
    assert "expected" not in digest_text(slack).lower()


def test_digest_zero_screenshots_rule_kept_with_result_files(slack):
    drive, sheets, _, markers = make_world(n_rows=3)
    add_result(drive, markers, 0, {"blocked": [1, 2, 3]})
    run(drive, sheets, [make_job()])
    text = digest_text(slack)
    assert "NO screenshots yet" in text
    assert "Fake Book: 0 screenshots saved" in text


def test_digest_result_read_failure_keeps_the_count(slack, monkeypatch, capsys):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 2, age_h=2)
    monkeypatch.setattr(sr, "results_since",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("drive hiccup")))
    _, line, _, _ = book_line(drive, sheets, markers, make_job())
    assert "Fake Book: 2 screenshots saved in the last 24 h" in line
    assert "::warning::" in capsys.readouterr().out


def test_digest_row_skipped_because_already_captured_counts_as_read(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 1, age_h=2)
    add_result(drive, markers, 0, {"blocked": [9]})
    add_result(drive, markers, 1, {"skipped": [9]})
    run(drive, sheets, [make_job()])
    text = digest_text(slack)
    assert "page never read" not in text and ":warning:" not in text
    assert "Blocked at least once: row 9 (1 of 2 runs)." in text


# ---------- fake Drive honours `fields`; paging; empty sheet; rows with no result ----------

def test_fake_drive_returns_only_requested_keys():
    drive, _, _, markers = make_world()
    add_result(drive, markers, 0, {"found": [1]})
    res = drive.files().list(q=f"'{markers}' in parents", fields="nextPageToken, files(name)").execute()
    assert res["files"] and all(set(f) == {"name"} for f in res["files"])


def test_digest_list_call_must_request_description(slack):
    """Guards the live digest: without `description` in fields the real API
    returns no row lists and the digest would silently show nothing."""
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 1, age_h=2)
    add_result(drive, markers, 0, {"found": [1, 2, 3]})
    _, line, _, _ = book_line(drive, sheets, markers, make_job())
    assert "over 1 runs." in line
    result_lists = [kw for name, kw in drive.files().calls
                    if name == "list" and "result_" not in kw["q"] and kw["q"].startswith(f"'{markers}'")
                    and "createdTime" in kw["q"]]
    assert result_lists and all("description" in kw["fields"] for kw in result_lists)


def test_results_since_reads_every_page():
    drive, _, _, markers = make_world()
    drive.files().page_size_cap = 2
    for h in range(5):
        add_result(drive, markers, h, {"found": [h + 1]})
    got = sr.results_since(drive, markers, SHEET, NOW - timedelta(hours=24))
    assert len(got) == 5
    lists = [kw for name, kw in drive.files().calls if name == "list"]
    assert len(lists) == 3  # 2 + 2 + 1 results


def test_digest_counts_runs_across_pages(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    drive.files().page_size_cap = 2
    add_shots(drive, book, 1, age_h=2)
    for h in range(5):
        add_result(drive, markers, h, {"found": [1, 2, 3]})
    _, line, _, _ = book_line(drive, sheets, markers, make_job())
    assert "over 5 runs." in line


def test_empty_sheet_gets_no_never_screenshotted_warning(slack):
    drive, sheets, _, markers = make_world(n_rows=0)
    notable, line, _, _ = book_line(drive, sheets, markers, make_job())
    assert "Fake Book: 0 screenshots saved" in line
    assert "NO screenshots yet" not in line and ":warning:" not in line
    assert notable is False


def test_rows_with_no_result_anywhere_are_named(slack):
    drive, sheets, book, markers = make_world(n_rows=5)
    add_shots(drive, book, 1, age_h=2)
    add_result(drive, markers, 0, {"found": [1, 2]})
    add_result(drive, markers, 1, {"found": [1], "error": [2]})
    run(drive, sheets, [make_job()])
    lines = digest_text(slack).split("\n")
    assert "No result recorded for rows 3-5." in lines
    assert len([ln for ln in lines if "No result recorded" in ln]) == 1
    assert ":warning:" not in "\n".join(ln for ln in lines if "No result recorded" in ln)


def test_row_with_no_result_is_named_alone(slack):
    drive, sheets, book, markers = make_world(n_rows=4)
    add_shots(drive, book, 1, age_h=2)
    add_result(drive, markers, 0, {"found": [1, 3], "not_found": [4]})
    run(drive, sheets, [make_job()])
    assert "No result recorded for row 2." in digest_text(slack).split("\n")


def test_healthy_day_prints_no_missing_result_line(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 3, age_h=2)
    add_result(drive, markers, 0, {"found": [1, 2], "blocked": [3]})
    add_result(drive, markers, 1, {"found": [1, 2], "skipped": [3]})
    notable, line, warnings, _ = book_line(drive, sheets, markers, make_job())
    assert notable is False
    assert "No result recorded" not in line and not warnings


def test_no_missing_result_line_without_any_runs(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 1, age_h=2)
    notable, line, warnings, _ = book_line(drive, sheets, markers, make_job())
    assert notable is False
    assert "No result recorded" not in line and not warnings
