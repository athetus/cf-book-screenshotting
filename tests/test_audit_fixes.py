"""Fixes from the review of the quiet-alerts change (30 Nov 2026)."""

import asyncio
import io
import json
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image, ImageDraw

import screenshot_runner as sr
from fakes import FakeDrive
from test_reliability import FakePage, ROW, _setup_run, _pngs
from test_digest import FOLDER, NOW, SHEET, IST, make_job, make_world, add_result, add_shots, book_line

UTC = timezone.utc


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(sr, "notify_slack", lambda t: out.append(t) or True)
    return out


@pytest.fixture
def at(monkeypatch):
    """A settable unix clock: at[0] is what time.time() returns."""
    t = [1_800_000_000]
    monkeypatch.setattr(sr.time, "time", lambda: t[0])
    return t


def _rows(*urls):
    return [["Fiction", u, "US", "Some Book"] for u in urls]


# ---------- 1. whitespace in keyword matching ----------

def test_keyword_in_text_collapses_any_whitespace_run():
    assert sr.keyword_in_text("Some Book", "#1 Some Book by Jane")
    assert sr.keyword_in_text("Some  Book ", "#1 Some Book by Jane")
    assert not sr.keyword_in_text("Some Book", "#1 Some\nBook by Jane")  # a line break is a boundary
    assert sr.keyword_in_text("Some Book", "#1 Some   Book")
    assert not sr.keyword_in_text("Some Book", "#1 SomeBook")


# ---------- 2. diagnostic for "does not look like a bestseller list" ----------

class _UrlPage(FakePage):
    def __init__(self, texts, href):
        super().__init__(texts)
        self._href = href

    async def evaluate(self, js, *args):
        if "location.href" in js:
            return self._href
        return await super().evaluate(js, *args)


def test_not_a_list_diagnostic_logs_no_page_text(capsys):
    body = "Sorry page not found 404. Secret Author wrote Secret Title. Accept cookies " + "x" * 300
    page = _UrlPage([body], "https://www.amazon.de/dp/B0SECRET12?ref=x")
    with pytest.raises(sr.RowError, match="does not look like a bestseller list"):
        asyncio.run(sr.process_row(page, ROW, FakeDrive(), "main", "", "L"))
    out = capsys.readouterr().out
    line = next(l for l in out.splitlines() if "diagnostic" in l)
    assert "at=www.amazon.de/dp" in line and "B0SECRET12" not in line
    assert "Secret" not in line and "ref=" not in line
    assert "hints=" in line and "sorry" in line and "404" in line and "cookie" in line
    assert "rank_badges=0" in line


def test_not_a_list_diagnostic_never_raises(capsys):
    class Broken(FakePage):
        async def evaluate(self, js, *args):
            if "location.href" in js:
                raise RuntimeError("page crashed")
            return await super().evaluate(js, *args)

    with pytest.raises(sr.RowError, match="does not look like a bestseller list"):
        asyncio.run(sr.process_row(Broken(["nothing here"]), ROW, FakeDrive(), "main", "", "L"))


def test_european_block_pages_count_as_blocked():
    # Text of Amazon's soft block page on four EU stores (30 Nov 2026).
    for text in ("Klicke auf die Schaltfl\u00e4che unten, um mit dem Einkauf fortzufahren\nWeiter shoppen",
                 "Cliquez sur le bouton ci-dessous pour continuer vos achats\nContinuer les achats",
                 "Fai clic sul pulsante qui sotto per continuare a fare acquisti\nContinua con gli acquisti",
                 "Haz clic en el bot\u00f3n de abajo para seguir comprando\nSeguir comprando"):
        assert sr.is_blocked_page("Amazon\n" + text + "\n")
    assert not sr.is_blocked_page("#1 Libro #2 Seguir comprando")  # the button text alone is not enough


# ---------- 3. streak alert that cannot be posted makes the run red ----------

def test_failed_streak_alert_fails_the_run(monkeypatch, at, capsys):
    monkeypatch.setattr(sr, "notify_slack", lambda t: False)
    drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "RAISE"})
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "http://127.0.0.1:9/configured")  # set, but the post fails
    asyncio.run(sr.cmd_run(entry))  # first error: no alert due, green
    at[0] += 3600
    monkeypatch.setattr(sr.sys, "argv", ["screenshot_runner.py", "run", "--job", entry])
    with pytest.raises(SystemExit) as e:
        sr.main()
    assert e.value.code == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "Slack" in out and "Book" not in out
    results = [f for f in drive.files().files.values() if f["name"].startswith("result_")]
    assert len(results) == 2  # the result file is still written first


# ---------- 4. no repeat alerts while result writes keep failing ----------

def _fail_result_writes(monkeypatch):
    real = sr.write_marker

    def flaky(d, markers_id, name, text, description=None):
        if name.startswith("result_"):
            raise RuntimeError("drive down")
        return real(d, markers_id, name, text, description)

    monkeypatch.setattr(sr, "write_marker", flaky)


def test_streak_alert_not_repeated_while_result_writes_fail(monkeypatch, sent, at):
    drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "RAISE"})
    asyncio.run(sr.cmd_run(entry))  # result written
    _fail_result_writes(monkeypatch)
    for _ in range(4):  # 2nd..5th error, none of their results written (each run red)
        at[0] += 3600
        with pytest.raises(RuntimeError, match="result file"):
            asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1


def test_new_streak_after_recovery_alerts_despite_old_alert_marker(monkeypatch, sent, at):
    texts = {"https://a/1": "RAISE"}
    drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), texts)
    monkeypatch.setattr(sr, "taken_since", lambda *a, **k: set())
    for t in ("RAISE", "RAISE", "#1 Some Book", "RAISE", "RAISE"):
        texts["https://a/1"] = t
        at[0] += 3600
        asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 2


def test_alert_marker_is_not_read_as_a_result(monkeypatch, sent, at):
    drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "RAISE"})
    asyncio.run(sr.cmd_run(entry))
    at[0] += 3600
    asyncio.run(sr.cmd_run(entry))
    assert len(sent) == 1
    names = [f["name"] for f in drive.files().files.values()]
    assert any(n.startswith("alerted_S_") for n in names)
    got = sr.results_since(drive, "mk", "S", datetime.now(UTC) - timedelta(hours=1))
    assert len(got) == 2


# ---------- 5. runs minutes apart count as one ----------

def _h(t, error=(), ok=()):
    return {"time": t, "error_keys": set(error), "ok_keys": set(ok)}


def test_streak_ignores_a_result_less_than_ten_minutes_old():
    k, now = "k1", 10_000
    assert sr.streak_alert_keys({k}, [_h(now - 240, error=[k])], now=now) == set()
    assert sr.streak_alert_keys({k}, [_h(now - 600, error=[k])], now=now) == {k}
    # the too-recent one is skipped; the one before it is "previous"
    assert sr.streak_alert_keys({k}, [_h(now - 3600, error=[k]), _h(now - 240, error=[k])], now=now) == {k}
    assert sr.streak_alert_keys({k}, [_h(now - 3600, ok=[k]), _h(now - 240, error=[k])], now=now) == set()


def test_burst_then_spaced_error_alerts_once(monkeypatch, sent, at):
    texts = {"https://a/1": "RAISE"}
    drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), texts)
    monkeypatch.setattr(sr, "taken_since", lambda *a, **k: set())
    base = at[0]
    texts["https://a/1"] = "#1 Some Book"
    asyncio.run(sr.cmd_run(entry))                 # 11:41 ok
    texts["https://a/1"] = "RAISE"
    at[0] = base + 3600 - 240
    asyncio.run(sr.cmd_run(entry))                 # 12:37 error (GitHub's own schedule)
    at[0] = base + 3600
    asyncio.run(sr.cmd_run(entry))                 # 12:41 error, 4 min later: same throttle
    assert sent == []
    at[0] = base + 7200
    asyncio.run(sr.cmd_run(entry))                 # 13:41 error: second spaced failure
    assert len(sent) == 1


# ---------- 6. blank screenshots ----------

def _png(img):
    b = io.BytesIO()
    img.save(b, format="PNG")
    return b.getvalue()


def _chart_like():
    """White page with a header bar, cover blocks and lines of text: much
    sparser than a real Top 100 page, so a safe lower bound."""
    img = Image.new("RGB", (1440, 900), "white")
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, 1440, 60), fill=(19, 25, 33))
    for i in range(4):
        x = 80 + i * 330
        d.rectangle((x, 140, x + 120, 320), fill=(90, 120, 160))
        for j in range(4):
            d.text((x, 340 + j * 20), "#%d Some Title by Author" % (i + 1), fill="black")
    return img


def test_blank_screenshot_detection():
    assert sr.is_blank_screenshot(_png(Image.new("RGB", (1440, 900), "white")))
    assert sr.is_blank_screenshot(_png(Image.new("RGB", (1440, 900), (40, 40, 40))))
    assert not sr.is_blank_screenshot(_png(_chart_like()))
    assert not sr.is_blank_screenshot(b"not a png")  # unreadable: not called blank


def test_blank_screenshot_is_a_row_error_and_not_uploaded():
    class BlankPage(FakePage):
        async def screenshot(self, full_page=False):
            return _png(Image.new("RGB", (1440, 900), "white"))

    drive = FakeDrive()
    with pytest.raises(sr.RowError, match="screenshot looks blank"):
        asyncio.run(sr.process_row(BlankPage(["#4 Some Book"]), ROW, drive, "main", "filt", "L"))
    assert drive.files().files == {}


# ---------- 7. still-not-found markers ----------

def _start_ago(hours, now=NOW):
    return (now.astimezone(IST) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")


def _marker_names(drive, markers):
    return [f["name"] for f in drive.files().files.values() if markers in f["parents"]]


def _list_calls(drive):
    return sum(1 for c in drive.files().calls if c[0] == "list")


def check(drive, sheets, jobs, now=NOW):
    return sr.post_still_not_found(drive, sheets, FOLDER, jobs, now)


def test_found_book_is_marked_and_later_checks_skip_it(sent):
    drive, sheets, _, markers = make_world(n_rows=3)
    add_result(drive, markers, 0, {"not_found": [1, 3], "found": [2]})
    job = make_job(start=_start_ago(50))
    assert check(drive, sheets, [job]) == 0
    found = [n for n in _marker_names(drive, markers) if n.startswith(f"found_{SHEET}_")]
    assert len(found) == 1
    before = _list_calls(drive)
    assert check(drive, sheets, [job], now=NOW + timedelta(hours=1)) == 0
    # only marker lookups (folder + not-found marker + found marker), no results listing
    assert _list_calls(drive) - before <= 3
    assert sent == []


def test_book_with_a_screenshot_file_is_marked_found(sent):
    drive, sheets, book, markers = make_world(n_rows=3)
    add_result(drive, markers, 0, {"not_found": [1, 2, 3]})
    add_shots(drive, book, 1, age_h=10)
    assert check(drive, sheets, [make_job(start=_start_ago(50))]) == 0
    assert any(n.startswith(f"found_{SHEET}_") for n in _marker_names(drive, markers))


def test_no_found_marker_without_evidence(sent):
    drive, sheets, _, markers = make_world(n_rows=3)  # no results at all yet
    assert check(drive, sheets, [make_job(start=_start_ago(50))]) == 0
    assert not any(n.startswith("found_") for n in _marker_names(drive, markers))


def test_still_not_found_marker_is_keyed_by_start_so_a_reused_sheet_alerts_again(sent):
    drive, sheets, _, markers = make_world(n_rows=3)
    add_result(drive, markers, 0, {"not_found": [1, 2, 3]})
    first = make_job(start=_start_ago(50))
    assert check(drive, sheets, [first]) == 1
    assert check(drive, sheets, [first], now=NOW + timedelta(hours=3)) == 0
    # the same sheet reused for a later promo
    later_now = NOW + timedelta(days=10)
    second = make_job(start=_start_ago(50, later_now))
    add_result(drive, markers, 0, {"not_found": [1, 2, 3]})
    for f in drive.files().files.values():  # result created inside the new window
        if f["name"].startswith("result_"):
            f["createdTime"] = later_now - timedelta(hours=1)
    assert check(drive, sheets, [second], now=later_now) == 1
    assert len(sent) == 2


def test_bare_sheet_marker_from_an_unreleased_format_is_ignored(sent):
    drive, sheets, _, markers = make_world(n_rows=3)
    add_result(drive, markers, 0, {"not_found": [1, 2, 3]})
    drive.files().add(f"stillnotfound_{SHEET}", markers, "text/plain")
    assert check(drive, sheets, [make_job(start=_start_ago(50))]) == 1
    assert not hasattr(sr, "LEGACY_NOT_FOUND_CUTOFF")


# ---------- 8. second review (30 Nov 2026) ----------

def _diag_line(href, capsys):
    page = _UrlPage(["nothing here"], href)
    with pytest.raises(sr.RowError, match="does not look like a bestseller list"):
        asyncio.run(sr.process_row(page, ROW, FakeDrive(), "main", "", "L"))
    return next(l for l in capsys.readouterr().out.splitlines() if "diagnostic" in l)


def test_diagnostic_hides_product_slug_and_userinfo(capsys):
    line = _diag_line("https://www.amazon.com/The-Quiet-Mind-Jane-Author-ebook/dp/B0X?ref=y", capsys)
    assert "at=www.amazon.com/other " in line
    assert "Quiet" not in line and "Jane" not in line and "ebook" not in line
    line = _diag_line("https://user:pw@www.amazon.com/gp/bestsellers/digital-text", capsys)
    assert "at=www.amazon.com/gp " in line
    assert "user" not in line and "pw" not in line and "bestsellers" not in line


def test_diagnostic_keeps_allow_listed_path_parts(capsys):
    for part in ("gp", "zgbs", "dp", "s", "errors", "ap"):
        assert f"at=www.amazon.de/{part} " in _diag_line(f"https://www.amazon.de/{part}/x/y", capsys)
    assert "at=www.amazon.de/ " in _diag_line("https://www.amazon.de/", capsys)
    assert "at=unknown " in _diag_line("about:blank", capsys)


def test_keyword_does_not_match_across_a_line_break():
    assert not sr.keyword_in_text("Quiet Mind", "#1\nThe Quiet\nMind Over Matter")
    assert sr.keyword_in_text("Quiet Mind", "#1\nThe Quiet   Mind\nby Jane")
    assert sr.keyword_in_text("Quiet\nMind", "#1 The Quiet Mind")  # newline in the keyword is a space
    assert sr.keyword_in_text("Quiet Mind", "#1 The Quiet Mind \nby Jane")
    # a text match still implies the locator pattern matches
    assert sr.keyword_pattern("Quiet\nMind").search("the quiet mind")


def test_row_errors_with_a_failed_result_write_make_the_run_red(monkeypatch, sent, at, capsys):
    _drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "RAISE"})
    _fail_result_writes(monkeypatch)
    monkeypatch.setattr(sr.sys, "argv", ["screenshot_runner.py", "run", "--job", entry])
    with pytest.raises(SystemExit) as e:
        sr.main()
    assert e.value.code == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "result file" in out and "Book" not in out


def test_clean_run_with_a_failed_result_write_stays_green(monkeypatch, sent, at):
    _drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "#1 Some Book"})
    _fail_result_writes(monkeypatch)
    asyncio.run(sr.cmd_run(entry))  # no raise
    assert sent == []


def test_results_are_stamped_with_the_run_start(monkeypatch, sent, at):
    _drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "RAISE"})
    real = sr.read_history
    calls = []

    def slow(*a, **k):
        if not calls:
            at[0] += 9 * 60  # the first run takes 9 minutes
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(sr, "read_history", slow)
    base = at[0]
    asyncio.run(sr.cmd_run(entry))   # starts at 0, error, finishes at minute 9
    at[0] = base + 15 * 60
    asyncio.run(sr.cmd_run(entry))   # starts 15 minutes after the first: a separate run
    assert len(sent) == 1


# ---------- 9. third review (30 Nov 2026) ----------

def _digest(drive, sheets, jobs, now=NOW):
    return sr.post_daily_digest(drive, sheets, FOLDER, jobs, [9, 19], now)


def test_digest_does_not_warn_a_book_that_ranked_earlier_in_its_window(sent):
    """Ranked before, now quiet for over 48 h: this is notable (owner,
    2026-12-04 - see _digest_book_line), since a book that stops producing
    entirely is worth a look, but it never gets the alarm-style "NO
    screenshots yet" wording - that stays reserved for a book that has
    never ranked at all."""
    drive, sheets, book, markers = make_world()
    add_shots(drive, book, 2, age_h=60)  # ranked on day 2, nothing in the last 24 h
    notable, line, _, _ = book_line(drive, sheets, markers, make_job(start=_start_ago(96)))
    assert notable is True
    assert "0 screenshots saved" in line and "NO screenshots" not in line


def test_digest_does_not_flag_a_book_quiet_for_under_48_hours_after_ranking(sent):
    """A book that ranked only recently (under 48 h ago) and has simply had
    one quiet day since is the ordinary ebb decision 0003 wanted silent -
    not the same as a book that has gone fully quiet for 48 h+."""
    drive, sheets, book, markers = make_world()
    add_shots(drive, book, 2, age_h=30)  # ranked 30 h ago: under the 48 h bar
    notable, line, _, _ = book_line(drive, sheets, markers, make_job(start=_start_ago(96)))
    assert notable is False
    assert "0 screenshots saved" in line and "NO screenshots" not in line


def test_digest_end_to_end_posts_the_full_line_for_a_silent_book(sent):
    """Through post_daily_digest itself, not just _digest_book_line: a book
    quiet for 48 h+ after ranking actually sends, with its full line (not
    the minimal "all okay" form), even though it has no warnings and is
    the only book that day."""
    drive, sheets, book, markers = make_world()
    add_shots(drive, book, 2, age_h=60)
    _digest(drive, sheets, [make_job(start=_start_ago(96))])
    assert len(sent) == 1
    assert "0 screenshots saved" in sent[0] and "NO screenshots" not in sent[0]
    assert "all okay" not in sent[0]


def test_digest_silence_boundary_is_48_hours(sent):
    """Just under 48 h since the last rank stays quiet; just over it
    becomes notable - the boundary is exactly DIGEST_ALERT_AFTER."""
    drive, sheets, book, markers = make_world()
    add_shots(drive, book, 2, age_h=47.9)
    notable, _, _, _ = book_line(drive, sheets, markers, make_job(start=_start_ago(96)))
    assert notable is False

    drive2, sheets2, book2, markers2 = make_world()
    add_shots(drive2, book2, 2, age_h=48.1)
    notable2, _, _, _ = book_line(drive2, sheets2, markers2, make_job(start=_start_ago(96)))
    assert notable2 is True


def test_digest_flags_a_book_never_found_since_its_start(sent):
    drive, sheets, book, _ = make_world()
    add_shots(drive, book, 2, age_h=80)  # before this window started: does not count
    _digest(drive, sheets, [make_job(start=_start_ago(50))])
    assert "NO screenshots yet" in sent[0]


def test_digest_reads_the_window_start_in_utc(sent):
    drive, sheets, book, markers = make_world()
    add_shots(drive, book, 1, age_h=93)  # 3 h after an IST start 96 h ago
    _, line, _, _ = book_line(drive, sheets, markers, make_job(start=_start_ago(96)))
    assert "NO screenshots" not in line


def test_digest_found_marker_or_found_result_counts_as_ranked(sent):
    drive, sheets, _, markers = make_world()
    job = make_job(start=_start_ago(96))
    drive.files().add(sr.found_marker_name(SHEET, job["start"]), markers, "text/plain")
    _, line, _, _ = book_line(drive, sheets, markers, job)
    assert "NO screenshots" not in line
    drive, sheets, _, markers = make_world()
    add_result(drive, markers, 0, {"found": [1]}, age_h=70)  # screenshot later moved away
    _, line, _, _ = book_line(drive, sheets, markers, make_job(start=_start_ago(96)))
    assert "NO screenshots" not in line


def test_digest_since_start_check_failure_still_posts_and_flags(sent, monkeypatch, capsys):
    drive, sheets, book, _ = make_world()
    add_shots(drive, book, 2, age_h=60)
    real = sr.files_since

    def flaky(d, folder_id, since):
        if since < NOW - timedelta(hours=25):
            raise RuntimeError("drive down")
        return real(d, folder_id, since)

    monkeypatch.setattr(sr, "files_since", flaky)
    assert _digest(drive, sheets, [make_job(start=_start_ago(96))]) is True
    assert "NO screenshots yet" in sent[0]
    assert "::warning::" in capsys.readouterr().out


def test_refused_alert_without_a_webhook_keeps_the_run_green(monkeypatch, at, capsys):
    drive, entry, _ = _setup_run(monkeypatch, _rows("https://a/1"), {"https://a/1": "RAISE"})
    asyncio.run(sr.cmd_run(entry))
    at[0] += 3600
    asyncio.run(sr.cmd_run(entry))  # alert due, no webhook: no raise
    assert "::warning::" in capsys.readouterr().out
    assert not any(f["name"].startswith("alerted_") for f in drive.files().files.values())


def test_keyword_with_a_line_break_matches_across_page_lines():
    assert sr.keyword_in_text("Quiet\nMind", "#1 The Quiet\nMind Over Matter")
    assert sr.keyword_in_text("Quiet\r\nMind", "#1 The Quiet\nMind")
    assert sr.keyword_in_text("Quiet Mind", "#1 The Quiet\nMind")
    assert not sr.keyword_in_text("Quiet Mind", "#1 The Quiet\nMind Over Matter")
    assert sr.keyword_pattern("Quiet\nMind").search("#1 The Quiet\nMind")


def test_block_markers_match_decomposed_text_and_hyphen_variants():
    decomposed = "Klicke auf die Schaltfläche unten, um mit dem Einkauf fortzufahren"
    assert sr.is_blocked_page("Amazon\n" + decomposed)
    assert sr.is_blocked_page("Cliquez sur le bouton ci‑dessous pour continuer vos achats")
    assert sr.is_blocked_page("Cliquez sur le bouton ci‐dessous pour continuer vos achats")
    assert not sr.is_blocked_page("#1 Libro #2 Seguir comprando")
