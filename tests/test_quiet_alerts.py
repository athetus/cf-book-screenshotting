"""Quiet alerting (owner decision 30 Nov 2026): "keyword not found" never
alerts or fails a run; row errors never make a run red and ping Slack once,
when the same URL errors in two results in a row; one alert per book when it
is still not found 48 h after its start."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

import screenshot_runner as sr
from fakes import FakeDrive, FakeSheets
from test_reliability import _setup_run, _pngs, BLOCKED
from test_digest import (FOLDER, NOW, SHEET, IST, make_job, make_world, add_result, add_shots, book_line)

UTC = timezone.utc


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(sr, "notify_slack", lambda t: out.append(t) or True)
    return out


@pytest.fixture
def clock(monkeypatch):
    """Each cmd_run gets a later unix time, so result files sort in order."""
    t = [1_800_000_000]

    def now():
        t[0] += 3600  # runs an hour apart: the 10-minute burst rule must not merge them
        return t[0]

    monkeypatch.setattr(sr.time, "time", now)
    return t


def _rows(*urls):
    return [["Fiction", u, "US", "Some Book"] for u in urls]


def _results(drive):
    out = []
    for f in drive.files().files.values():
        if f["parents"] == ["mk"] and f["name"].startswith("result_"):
            out.append((f["name"], json.loads(f["description"])))
    return sorted(out)


# ---------- not found: silent, never fails ----------

def test_only_not_found_rows_are_silent_and_marked_done(monkeypatch, sent):
    drive, entry, hkey = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "#1 Other #2 More"})
    asyncio.run(sr.cmd_run(entry))
    assert sent == []
    assert sr.chunk_done(drive, "mk", "S", hkey, 0, 1)
    assert [d["not_found"] for _, d in _results(drive)] == [[1]]


# ---------- row errors: never red, no marker, retry path ----------

def test_every_row_erroring_exits_zero_with_warning_and_no_marker(monkeypatch, sent, capsys):
    drive, entry, hkey = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "RAISE"})
    asyncio.run(sr.cmd_run(entry))  # no SystemExit
    assert "::warning::" in capsys.readouterr().out
    assert not sr.chunk_done(drive, "mk", "S", hkey, 0, 1)
    assert sent == []  # first error is silent


def test_many_errors_do_not_fail_the_run(monkeypatch, sent):
    texts = {"https://a/0": "#1 Some Book", "https://a/1": "RAISE", "https://a/2": "RAISE", "https://a/3": "RAISE"}
    drive, entry, hkey = _setup_run(monkeypatch, _rows(*texts), texts)
    asyncio.run(sr.cmd_run(entry))
    assert len(_pngs(drive, "main")) == 1
    assert not sr.chunk_done(drive, "mk", "S", hkey, 0, 4)


def test_blocked_rows_do_not_fail_the_run(monkeypatch, sent):
    monkeypatch.setattr(sr, "BLOCKED_RETRY_WAIT_S", 0)
    drive, entry, hkey = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": BLOCKED})
    asyncio.run(sr.cmd_run(entry))
    assert not sr.chunk_done(drive, "mk", "S", hkey, 0, 1)
    assert [d["blocked"] for _, d in _results(drive)] == [[1]]


def test_retry_reruns_only_the_errored_rows_then_marks_done(monkeypatch, sent, clock):
    texts = {"https://a/1": "#1 Some Book", "https://a/2": "RAISE"}
    drive, entry, hkey = _setup_run(monkeypatch, _rows(*texts), texts)
    asyncio.run(sr.cmd_run(entry))
    assert not sr.chunk_done(drive, "mk", "S", hkey, 0, 2)
    texts["https://a/2"] = "#2 Some Book"  # the :25 retry: page loads fine now
    asyncio.run(sr.cmd_run(entry))
    second = _results(drive)[-1][1]
    assert second["skipped"] == [1] and second["found"] == [2]
    assert sr.chunk_done(drive, "mk", "S", hkey, 0, 2)
    assert len(_pngs(drive, "main")) == 2
    assert sent == []


def test_crash_still_fails_the_run(monkeypatch):
    drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "#1 Some Book"})

    def boom(*a, **k):
        raise RuntimeError("sheets down")

    monkeypatch.setattr(sr, "load_rows", boom)
    monkeypatch.setattr(sr.sys, "argv", ["screenshot_runner.py", "run", "--job", entry])
    with pytest.raises(SystemExit) as e:
        sr.main()
    assert e.value.code == 1


# ---------- result files record URL keys ----------

def test_result_file_records_url_keys(monkeypatch, sent, clock):
    texts = {"https://a/1": "#1 Some Book", "https://a/2": "RAISE", "https://a/3": "#1 Other #2 More"}
    drive, entry, _ = _setup_run(monkeypatch, _rows(*texts), texts)
    asyncio.run(sr.cmd_run(entry))
    data = _results(drive)[0][1]
    assert data["url_keys"] == {
        "error": [sr.url_key("https://a/2")],
        "ok": sorted([sr.url_key("https://a/1"), sr.url_key("https://a/3")]),
    }


def test_deferred_rows_are_not_recorded_as_processed(monkeypatch, sent, clock):
    drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "#1 Some Book"})
    monkeypatch.setattr(sr, "RUN_BUDGET_S", -1)
    asyncio.run(sr.cmd_run(entry))
    assert _results(drive)[0][1]["url_keys"] == {"error": [], "ok": []}


def test_url_keys_dropped_when_description_would_be_too_long(monkeypatch):
    drive = FakeDrive()
    monkeypatch.setattr(sr, "RESULT_MAX_CHARS", 50)
    sr.write_result(drive, "mk", "S", "h", 0, 3, {"found": [1, 2, 3]},
                    {"error": ["aaaaaa"], "ok": ["bbbbbb", "cccccc", "dddddd"]})
    (f,) = drive.files().files.values()
    data = json.loads(f["description"])
    assert data["found"] == [1, 2, 3] and "url_keys" not in data


def test_read_results_sorts_by_time_and_tolerates_bad_url_keys():
    drive = FakeDrive()
    f = drive.files()
    f.add("result_S_h2_0-5_300", "mk", description=json.dumps({"error": [1], "url_keys": "junk"}))
    f.add("result_S_h1_0-5_100", "mk", description=json.dumps({"found": [1]}))  # old format
    f.add("result_S_h1_0-5_200", "mk", description=json.dumps(
        {"error": [2], "url_keys": {"error": ["abc123"], "ok": ["def456"]}}))
    got = sr.read_results(drive, "mk", "S", datetime.now(UTC) - timedelta(hours=1))
    assert [r["time"] for r in got] == [100, 200, 300]
    assert got[0]["error_keys"] == set() and got[0]["ok_keys"] == set()
    assert got[1]["error_keys"] == {"abc123"} and got[1]["ok_keys"] == {"def456"}
    assert got[2]["outcomes"]["error"] == [1] and got[2]["error_keys"] == set()


# ---------- streak rule (pure) ----------

def _h(error=(), ok=()):
    return {"error_keys": set(error), "ok_keys": set(ok)}


def test_streak_rule():
    k = "k1"
    assert sr.streak_alert_keys({k}, []) == set()                              # first error
    assert sr.streak_alert_keys({k}, [_h(ok=[k])]) == set()                    # first after ok
    assert sr.streak_alert_keys({k}, [_h(error=[k])]) == {k}                   # second, no earlier
    assert sr.streak_alert_keys({k}, [_h(ok=[k]), _h(error=[k])]) == {k}       # second after ok
    assert sr.streak_alert_keys({k}, [_h(error=[k]), _h(error=[k])]) == set()  # third
    # results that do not contain the URL (other chunks, old files) are skipped
    assert sr.streak_alert_keys({k}, [_h(ok=[k]), _h(error=[k]), _h(ok=["x"]), _h()]) == {k}


# ---------- streak rule end to end ----------

def test_error_streak_alerts_once_at_two_and_resets_after_recovery(monkeypatch, sent, clock):
    texts = {"https://a/1": "#1 Some Book", "https://a/2": "RAISE"}
    drive, entry, _ = _setup_run(monkeypatch, _rows(*texts), texts)
    asyncio.run(sr.cmd_run(entry))
    assert sent == []                                  # 1st error: silent
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1                              # 2nd in a row: one alert
    assert "Book" in sent[0] and "row 2" in sent[0] and "twice in a row" in sent[0]
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1                              # 3rd: silent
    texts["https://a/2"] = "#2 Some Book"
    asyncio.run(sr.cmd_run(entry))                     # recovered
    texts["https://a/2"] = "RAISE"
    monkeypatch.setattr(sr, "taken_since", lambda *a, **k: set())  # new hour: nothing taken yet
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1                              # 1st error after recovery: silent
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 2                              # 2nd: alerts again


def test_two_rows_reaching_two_errors_send_one_message(monkeypatch, sent, clock):
    texts = {"https://a/1": "RAISE", "https://a/2": "RAISE"}
    drive, entry, _ = _setup_run(monkeypatch, _rows(*texts), texts)
    asyncio.run(sr.cmd_run(entry))
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1 and "rows 1, 2" in sent[0]


def test_expected_market_streak_alert_is_suppressed(monkeypatch, sent, clock, capsys):
    """A German row (en-DE, the one documented accepted-residual-blocking
    market) reaching a two-in-a-row streak sends no Slack ping at all - the
    owner only wants a ping when an action follows - but it is logged."""
    monkeypatch.setattr(sr, "BLOCKED_RETRY_WAIT_S", 0)
    texts = {"https://a.de/1": BLOCKED}
    drive, entry, _ = _setup_run(monkeypatch, _rows(*texts), texts)
    asyncio.run(sr.cmd_run(entry))
    asyncio.run(sr.cmd_run(entry))
    assert sent == []
    assert "streak alert for row 1 suppressed" in capsys.readouterr().out


def test_non_expected_market_streak_alert_still_sends(monkeypatch, sent, clock):
    """The same streak on a row that is not in EXPECTED_BLOCK_LOCALES still
    alerts: nothing here should be silently softened."""
    monkeypatch.setattr(sr, "BLOCKED_RETRY_WAIT_S", 0)
    texts = {"https://a/1": BLOCKED}
    drive, entry, _ = _setup_run(monkeypatch, _rows(*texts), texts)
    asyncio.run(sr.cmd_run(entry))
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1 and "twice in a row" in sent[0]


def test_mixed_rows_still_alert(monkeypatch, sent, clock):
    """One expected-market row and one other row reaching a streak together:
    the other row is the one worth looking at, so this still alerts."""
    monkeypatch.setattr(sr, "BLOCKED_RETRY_WAIT_S", 0)
    texts = {"https://a.de/1": BLOCKED, "https://a/2": "RAISE"}
    drive, entry, _ = _setup_run(monkeypatch, _rows(*texts), texts)
    asyncio.run(sr.cmd_run(entry))
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1 and "rows 1, 2" in sent[0]


def test_two_expected_market_rows_still_alert(monkeypatch, sent, clock):
    """Two German rows blocked together is a wider outage than the documented
    one-row-a-day baseline, so it must not be suppressed either."""
    monkeypatch.setattr(sr, "BLOCKED_RETRY_WAIT_S", 0)
    texts = {"https://a.de/1": BLOCKED, "https://b.de/2": BLOCKED}
    drive, entry, _ = _setup_run(monkeypatch, _rows(*texts), texts)
    asyncio.run(sr.cmd_run(entry))
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1 and "rows 1, 2" in sent[0]


def test_staggered_second_expected_market_row_still_alerts(monkeypatch, sent, clock):
    """Two German rows reaching their own two-in-a-row streak in DIFFERENT
    runs, but simultaneously blocked once both have: the first one's streak
    alert is suppressed alone, but by the time the second reaches it, both
    are down together, so that one must still alert - a staggered outage is
    not the one-row-a-day baseline just because no single run looks like it."""
    monkeypatch.setattr(sr, "BLOCKED_RETRY_WAIT_S", 0)
    # Row 2 succeeds on the first call below; without this it would be marked
    # "already done this hour" and skipped on every later call, so changing
    # its text to BLOCKED afterwards would never actually be reprocessed.
    monkeypatch.setattr(sr, "taken_since", lambda *a, **k: set())
    texts = {"https://a.de/1": BLOCKED, "https://b.de/2": "#1 Some Book"}
    drive, entry, _ = _setup_run(monkeypatch, _rows(*texts), texts)
    asyncio.run(sr.cmd_run(entry))  # row 1: 1st block, row 2: fine
    asyncio.run(sr.cmd_run(entry))  # row 1: 2nd in a row - suppressed alone
    assert sent == []
    texts["https://b.de/2"] = BLOCKED
    asyncio.run(sr.cmd_run(entry))  # row 2: 1st block (row 1 still blocked, not re-alerting)
    assert sent == []
    asyncio.run(sr.cmd_run(entry))  # row 2: 2nd in a row, WITH row 1 also still blocked
    assert len(sent) == 1 and "row 2" in sent[0]


def test_expected_market_row_error_that_is_not_a_block_still_alerts(monkeypatch, sent, clock):
    """A German row failing for a reason other than Amazon's block page (here,
    a nav timeout) is not the documented pattern, even though the market
    matches: suppression must require an actual block, not just a locale."""
    monkeypatch.setattr(sr, "BLOCKED_RETRY_WAIT_S", 0)
    texts = {"https://a.de/1": "RAISE"}
    drive, entry, _ = _setup_run(monkeypatch, _rows(*texts), texts)
    asyncio.run(sr.cmd_run(entry))
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1 and "row 1" in sent[0]


def test_streak_is_keyed_by_url_and_survives_row_reorder(monkeypatch, sent, clock):
    texts = {"https://a/1": "#1 Some Book", "https://a/2": "RAISE"}
    drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1", "https://a/2"), texts)
    asyncio.run(sr.cmd_run(entry))
    sheets = sr.build("sheets", "v4")
    sheets.spreadsheets()._values._ranges[("S", "A:D")] = [["c", "u", "co", "k"]] + _rows("https://a/2", "https://a/1")
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1 and "row 1" in sent[0]


def test_different_url_at_the_same_row_number_does_not_alert(monkeypatch, sent, clock):
    texts = {"https://a/1": "RAISE", "https://a/2": "RAISE"}
    drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), texts)
    asyncio.run(sr.cmd_run(entry))
    sheets = sr.build("sheets", "v4")
    sheets.spreadsheets()._values._ranges[("S", "A:D")] = [["c", "u", "co", "k"]] + _rows("https://a/2")
    asyncio.run(sr.cmd_run(entry))
    assert sent == []


def test_old_format_result_files_never_count_toward_a_streak(monkeypatch, sent, clock):
    drive, entry, hkey = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "RAISE"})
    drive.files().add(f"result_S_{hkey}_0-1_1700000000", "mk", "text/plain",
                      description=json.dumps({"found": [], "not_found": [], "blocked": [], "error": [1], "skipped": []}))
    asyncio.run(sr.cmd_run(entry))
    assert sent == []
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1


def test_history_read_failure_is_silent_and_run_stays_green(monkeypatch, sent, clock, capsys):
    drive, entry, hkey = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "RAISE"})
    asyncio.run(sr.cmd_run(entry))
    monkeypatch.setattr(sr, "read_history", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("drive")))
    asyncio.run(sr.cmd_run(entry))
    assert sent == []
    assert "::warning::could not read earlier results" in capsys.readouterr().out
    assert len(_results(drive)) == 2  # the result file is still written


def test_alert_still_sent_when_result_write_fails(monkeypatch, sent, clock):
    drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "RAISE"})
    asyncio.run(sr.cmd_run(entry))
    real = sr.write_marker

    def flaky(d, markers_id, name, text, description=None):
        if name.startswith("result_"):
            raise RuntimeError("drive down")
        return real(d, markers_id, name, text, description)

    monkeypatch.setattr(sr, "write_marker", flaky)
    with pytest.raises(RuntimeError, match="result file"):  # red, but only after the alert
        asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1


def test_streak_alert_text_stays_out_of_public_logs(monkeypatch, sent, clock, capsys):
    drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "RAISE"})
    asyncio.run(sr.cmd_run(entry))
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1
    assert "Book" not in capsys.readouterr().out.replace("Some Book", "")


# ---------- digest: rows still failing ----------

@pytest.fixture
def slack(monkeypatch):
    out = []
    monkeypatch.setattr(sr, "notify_slack", lambda text: out.append(text) or True)
    return out


def test_digest_lists_rows_still_failing_at_the_latest_check(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 1, age_h=2)
    add_result(drive, markers, 0, {"found": [1, 2], "error": [3]})
    add_result(drive, markers, 1, {"found": [1, 3], "error": [2]})
    sr.post_daily_digest(drive, sheets, FOLDER, [make_job()], [9, 19], NOW)
    lines = slack[0].split("\n")
    assert ":warning: Fake Book: still failing at the latest check: rows 2" in lines


def test_digest_still_failing_not_repeated_for_never_read_rows(slack):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_shots(drive, book, 1, age_h=2)
    add_result(drive, markers, 0, {"found": [1], "blocked": [9]})
    add_result(drive, markers, 1, {"found": [1], "blocked": [9]})
    sr.post_daily_digest(drive, sheets, FOLDER, [make_job()], [9, 19], NOW)
    assert "still failing" not in slack[0]


def test_digest_no_screenshot_warning_waits_48_hours(slack):
    drive, sheets, _, markers = make_world()
    start = (NOW.astimezone(IST) - timedelta(hours=47)).strftime("%Y-%m-%d %H:%M")
    _, line, _, _ = book_line(drive, sheets, markers, make_job(start=start))
    assert "NO screenshots" not in line


def test_digest_no_screenshot_warning_after_48_hours(slack):
    drive, sheets, _, _ = make_world()
    start = (NOW.astimezone(IST) - timedelta(hours=49)).strftime("%Y-%m-%d %H:%M")
    sr.post_daily_digest(drive, sheets, FOLDER, [make_job(start=start)], [9, 19], NOW)
    assert "NO screenshots yet" in slack[0]


# ---------- 48 h "still not found" alert ----------

def _start_ago(hours):
    return (NOW.astimezone(IST) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")


def _not_found_world(hours_ago=50):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_result(drive, markers, 0, {"not_found": [1, 2, 3]})
    return drive, sheets, book, markers, [make_job(start=_start_ago(hours_ago))]


def check(drive, sheets, jobs, now=NOW):
    return sr.post_still_not_found(drive, sheets, FOLDER, jobs, now)


def test_still_not_found_alert_fires_once_after_48_hours(slack):
    drive, sheets, _, markers, jobs = _not_found_world()
    assert check(drive, sheets, jobs) == 1
    assert slack == [":warning: Fake Book: not found on any chart 48 h after its start; "
                     "check the sheet's keywords and URLs (Top 100 Free, tf=1)."]
    names = [f["name"] for f in drive.files().files.values() if markers in f["parents"]]
    start_key = jobs[0]["start"].astimezone(UTC).strftime("%Y%m%dT%H%MZ")
    assert f"stillnotfound_{SHEET}_{start_key}" in names
    assert check(drive, sheets, jobs, now=NOW + timedelta(hours=5)) == 0
    assert len(slack) == 1


def test_still_not_found_not_before_48_hours(slack):
    drive, sheets, _, _, jobs = _not_found_world(hours_ago=47)
    assert check(drive, sheets, jobs) == 0 and slack == []


def test_still_not_found_not_when_any_result_found_a_screenshot(slack):
    drive, sheets, _, markers, jobs = _not_found_world()
    add_result(drive, markers, 1, {"found": [2]})
    assert check(drive, sheets, jobs) == 0 and slack == []


def test_still_not_found_not_when_a_screenshot_file_exists(slack):
    drive, sheets, book, _, jobs = _not_found_world()
    add_shots(drive, book, 1, age_h=10)
    assert check(drive, sheets, jobs) == 0 and slack == []


def test_still_not_found_not_without_any_not_found_result(slack):
    drive, sheets, _, _ = make_world(n_rows=3)
    assert check(drive, sheets, [make_job(start=_start_ago(50))]) == 0 and slack == []


def test_still_not_found_not_outside_the_window(slack):
    drive, sheets, _, _, _ = _not_found_world()
    job = make_job(start=_start_ago(80), stop=_start_ago(1))
    assert check(drive, sheets, [job]) == 0 and slack == []


def test_still_not_found_failed_post_leaves_no_marker(monkeypatch):
    monkeypatch.setattr(sr, "notify_slack", lambda t: False)
    drive, sheets, _, markers, jobs = _not_found_world()
    assert check(drive, sheets, jobs) == 0
    assert not any(f["name"].startswith("stillnotfound_") for f in drive.files().files.values())


def test_still_not_found_one_broken_book_does_not_stop_others(slack, monkeypatch, capsys):
    drive, sheets, _, _, jobs = _not_found_world()
    broken = make_job(start=_start_ago(50), sheet_id="BROKEN")
    add_result(drive, markers_of(drive), 0, {"not_found": [1]}, sheet="BROKEN")  # title read then fails
    assert check(drive, sheets, [broken] + jobs) == 1
    assert "::warning::" in capsys.readouterr().out


def markers_of(drive):
    return next(i for i, f in drive.files().files.items() if f["name"] == sr.MARKERS_FOLDER)


def test_still_not_found_alerts_once_for_a_multi_chunk_book(monkeypatch, tmp_path):
    from test_reliability import _setup_dispatch
    sent = []
    monkeypatch.setattr(sr, "notify_slack", lambda t: sent.append(t) or True)
    monkeypatch.setattr(sr, "post_daily_digest", lambda *a, **k: False)
    out, drive = _setup_dispatch(monkeypatch, tmp_path, 25)
    sheets = sr.build("sheets", "v4")
    ranges = sheets.spreadsheets()._values._ranges
    ranges[("ctl", "Settings!A:B")][2] = ["chunk_rows", "10"]
    for row in ranges[("ctl", "Jobs!A:D")][1:]:
        row[1] = (datetime.now(IST) - timedelta(hours=60)).strftime("%Y-%m-%d %H:%M")
    sr.cmd_dispatch()  # creates folders and the markers folder
    markers = next(i for i, f in drive.files().files.items() if f["name"] == sr.MARKERS_FOLDER)
    for start, end in ((0, 10), (10, 20), (20, 25)):
        drive.files().add(f"result_DATA1_h_{start}-{end}_1", markers, "text/plain",
                          description=json.dumps({"not_found": list(range(start + 1, end + 1))}))
    sr.cmd_dispatch()
    sr.cmd_dispatch()
    assert len(_outputs_matrix(out)) == 3  # three chunks dispatched
    assert len([t for t in sent if "not found on any chart" in t]) == 1


def _outputs_matrix(path):
    lines = [l for l in path.read_text().splitlines() if l.startswith("matrix=")]
    return json.loads(lines[-1].split("=", 1)[1])


def test_dispatch_survives_still_not_found_failure(monkeypatch, tmp_path, capsys):
    from test_reliability import _setup_dispatch
    monkeypatch.setattr(sr, "post_daily_digest", lambda *a, **k: False)
    monkeypatch.setattr(sr, "post_still_not_found", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    out, _ = _setup_dispatch(monkeypatch, tmp_path, 3)
    sr.cmd_dispatch()
    assert "has_jobs=true" in out.read_text()
    assert "::warning::still-not-found check failed" in capsys.readouterr().out


def test_still_not_found_stops_checking_books_after_its_deadline(slack, capsys):
    drive, sheets, _, _, jobs = _not_found_world()
    other = make_job(start=_start_ago(50), sheet_id="OTHER")
    ticks = iter([0, 0, 100, 100, 100])
    got = sr.post_still_not_found(drive, sheets, FOLDER, jobs + [other], NOW,
                                  max_seconds=50, clock=lambda: next(ticks))
    assert got == 1 and len(slack) == 1  # the first book was checked, the second skipped
    assert "time limit" in capsys.readouterr().out
