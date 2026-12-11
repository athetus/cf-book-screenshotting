"""Screenshot automation.

Subcommands:
  dispatch  Read the control sheet, find jobs that should run now, create
            per-sheet subfolders in Drive, split each sheet into row chunks
            and emit a matrix of chunks to GITHUB_OUTPUT.
  run       Process one chunk of a data sheet: visit each URL, screenshot
            the viewport when the keyword is found, upload to the given Drive
            subfolder.
"""

import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import socket
import sys
import time
import unicodedata
import urllib.request
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont, ImageStat
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload
from playwright.async_api import async_playwright

# Every socket (Drive and Sheets HTTP calls) gets a hard 120-second deadline,
# so a stalled request raises instead of hanging until the job timeout.
socket.setdefaulttimeout(120)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive",
]

VIEWPORT = {"width": 1440, "height": 900}
NAV_TIMEOUT_MS = 45000
PAGE_CLOSE_TIMEOUT_S = 15  # closing a stuck page must not stall the chunk
EVAL_TIMEOUT_S = 60  # page.evaluate on a hung page must not stall the chunk
ROW_TIMEOUT_S = 240  # whole-row ceiling (two loads, a block retry, screenshot, upload)
POST_LOAD_WAIT_MS = 2500
# A row still blocked after its in-row retry gets this many more tries at the
# end of the chunk, each in a brand-new browser context after this wait (a
# fresh context loaded blocked regional pages where the reused one did not).
BLOCKED_RETRY_ATTEMPTS = 2
BLOCKED_RETRY_WAIT_S = 30
# Amazon's soft block page has a "continue shopping" button. Clicking it and
# reloading the original URL gave the ranked list in 28 of 28 blocked loads
# (probe on 25 Nov 2026, 20 loads per arm on two regional hosts).
CLICK_CYCLES = 2
POST_CLICK_WAIT_MS = 3000
CONTINUE_SELECTOR = (
    'button:has-text("continue shopping"), a:has-text("continue shopping"), '
    '[role=button]:has-text("continue shopping"), input[value*="continue shopping" i]'
)
DEFAULT_RUN_HOURS = [9, 19]
# Rows per matrix job. ~7 s per row, so 120 rows is ~15 minutes, well inside
# the job's timeout. Override with Settings!chunk_rows in the control sheet.
DEFAULT_CHUNK_ROWS = 120
# Stop starting new rows after this many seconds, well before the job's
# 45-minute timeout (setup runs first), so a chunk slowed down by blocked pages still ends
# cleanly; the next trigger this hour picks up the rest.
RUN_BUDGET_S = 33 * 60  # plus ~5 min setup and one slow row stays under 45
MAX_CHUNK_ROWS = 200  # larger chunks risk the job timeout
MAX_MATRIX_JOBS = 256  # GitHub's limit per workflow run
# Read-only Drive/Sheets calls are safe to retry. Uploads are not (a retry
# after a timeout can create a second file), see upload_to_drive.
READ_RETRIES = 3
UPLOAD_ATTEMPTS = 3
# Shrink the page before scrolling to the keyword so more of the page (ideally
# including context above the keyword) fits into the viewport screenshot.
ZOOM_OUT_FACTOR = "70%"
# Amazon serves these instead of the list when it blocks or throttles a client.
BLOCKED_MARKERS = (
    "enter the characters you see below",
    "sorry, we just need to make sure you're not a robot",
    "request was throttled",
    "to discuss automated access to amazon data",
    "click the button below to continue shopping",
    # The same soft block page on the German, French, Italian and Spanish
    # stores, copied from Amazon's own pages on 30 Nov 2026
    # (https://www.amazon.{de,fr,it,es}/errors/validateCaptcha). Whole
    # sentences only, never a short phrase a normal page could contain.
    "klicke auf die schaltfläche unten, um mit dem einkauf fortzufahren",
    "cliquez sur le bouton ci-dessous pour continuer vos achats",
    "fai clic sul pulsante qui sotto per continuare a fare acquisti",
    "haz clic en el botón de abajo para seguir comprando",
)
MATRIX_SEP = "|"
# Drive folder (inside DRIVE_FOLDER_ID) holding one small marker file per
# finished chunk and local hour.
MARKERS_FOLDER = "_screenshot_run_markers"


def get_credentials():
    key_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "credentials.json")
    return Credentials.from_service_account_file(key_path, scopes=SCOPES)


def slugify(s, max_len=60):
    s = re.sub(r"[^\w\-]+", "_", (s or "").strip())[:max_len]
    return s.strip("_") or "x"


def extract_sheet_id(url_or_id):
    s = (url_or_id or "").strip()
    m = re.search(r"/d/([a-zA-Z0-9_-]+)", s)
    return m.group(1) if m else s


def public_text(value, limit=300):
    """Text safe for the public run logs: URLs (which can carry book titles)
    are replaced, and long messages cut."""
    text = str(value)
    # Playwright puts the whole URL in quotes ("navigating to \"...\""),
    # and a URL can contain spaces: hide quoted URLs whole first.
    text = re.sub(r"([\"'])https?://.*?\1", r"\1<url>\1", text)
    text = re.sub(r"https?://\S+", "<url>", text)
    # Links written without a scheme (www.amazon.com/Book-Title/...).
    text = re.sub(r"\b(?:[\w-]+\.)+[a-z]{2,}(?::\d+)?/\S*", "<url>", text, flags=re.I)
    # Drive/Sheets query strings name files (category, country, book title).
    text = re.sub(r"\bq=\S+", "q=<query>", text)
    # Quoted names in Drive/Sheets errors (name contains 'Book Title').
    text = re.sub(r"'[^']{3,}'", "'<text>'", text)
    return text[:limit]


def _drive_quote(s):
    return s.replace("\\", "\\\\").replace("'", "\\'")


# ---------- Slack ----------

def slack_configured():
    return bool(os.environ.get("SLACK_WEBHOOK_URL", "").strip())


def notify_slack(text):
    """Post to SLACK_WEBHOOK_URL if it is set. Never raises."""
    if not slack_configured():
        return False
    url = os.environ["SLACK_WEBHOOK_URL"].strip()
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps({"text": text}).encode(),
            headers={"Content-type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=20).read()
        return True
    except Exception as e:
        print(f"  slack notify failed: {public_text(e)}", file=sys.stderr, flush=True)
        return False


# ---------- Drive ----------

def find_subfolder(drive_service, parent_id, name):
    """Id of the named folder under parent_id, or None. Never creates one."""
    q = (
        f"name = '{_drive_quote(name)}' "
        f"and mimeType = 'application/vnd.google-apps.folder' "
        f"and '{parent_id}' in parents and trashed = false"
    )
    res = drive_service.files().list(
        q=q,
        fields="files(id,name)",
        includeItemsFromAllDrives=True,
        supportsAllDrives=True,
    ).execute(num_retries=READ_RETRIES)
    return res["files"][0]["id"] if res.get("files") else None


def find_or_create_subfolder(drive_service, parent_id, name):
    found = find_subfolder(drive_service, parent_id, name)
    if found:
        return found
    created = drive_service.files().create(
        body={
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        },
        fields="id",
        supportsAllDrives=True,
    ).execute()
    return created["id"]


def find_file_by_name(drive_service, folder_id, name):
    q = f"name = '{_drive_quote(name)}' and '{folder_id}' in parents and trashed = false"
    res = drive_service.files().list(
        q=q,
        fields="files(id)",
        includeItemsFromAllDrives=True,
        supportsAllDrives=True,
        pageSize=1,
    ).execute(num_retries=READ_RETRIES)
    files = res.get("files", [])
    return files[0]["id"] if files else None


def upload_to_drive(drive_service, folder_id, name, data, sleep=None):
    """Upload a PNG; returns the file id.

    A create that times out may still have landed, so before trying again we
    look for the file by its (timestamped, unique) name instead of blindly
    re-sending it, which would leave a duplicate.
    """
    sleep = sleep or time.sleep
    last_exc = None
    for attempt in range(1, UPLOAD_ATTEMPTS + 1):
        if attempt > 1:
            sleep(2 ** attempt)
            try:
                existing = find_file_by_name(drive_service, folder_id, name)
            except Exception as e:
                existing = None
                print(f"  upload check failed: {public_text(e)}", flush=True)
            if existing:
                return existing
        try:
            media = MediaIoBaseUpload(io.BytesIO(data), mimetype="image/png", resumable=False)
            created = drive_service.files().create(
                body={"name": name, "parents": [folder_id]},
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            ).execute()
            return created["id"]
        except Exception as e:
            last_exc = e
            print(f"  upload attempt {attempt} failed: {public_text(e)}", flush=True)
    try:
        existing = find_file_by_name(drive_service, folder_id, name)
    except Exception:
        existing = None
    if existing:
        return existing
    raise last_exc


def _is_not_found(exc):
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "resp", None), "status", None)
    return str(status) == "404"


def delete_from_drive(drive_service, file_id):
    """Delete a file; a file that is already gone counts as deleted."""
    try:
        drive_service.files().delete(fileId=file_id, supportsAllDrives=True).execute(
            num_retries=READ_RETRIES
        )
    except HttpError as e:
        if _is_not_found(e):
            return
        raise


# ---------- URL banner ----------

URL_BAR_HEIGHT = 48
URL_BAR_BG = (222, 225, 230)
URL_PILL_BG = (255, 255, 255)
URL_PILL_BORDER = (200, 203, 209)
URL_TEXT_COLOR = (60, 64, 67)


def _load_font(size):
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",          # ubuntu runner
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "C:/Windows/Fonts/arial.ttf",                                # local dev
    ):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def add_url_banner(png_bytes, url):
    """Stamp a browser-style address bar above the screenshot showing the URL."""
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    banner = Image.new("RGB", (img.width, img.height + URL_BAR_HEIGHT), URL_BAR_BG)
    banner.paste(img, (0, URL_BAR_HEIGHT))
    draw = ImageDraw.Draw(banner)

    pad = 12
    pill = (pad, 8, img.width - pad, URL_BAR_HEIGHT - 8)
    draw.rounded_rectangle(pill, radius=16, fill=URL_PILL_BG, outline=URL_PILL_BORDER)

    font = _load_font(16)
    text_x = pill[0] + 14
    max_w = pill[2] - text_x - 14
    text = url
    if draw.textlength(text, font=font) > max_w:
        while text and draw.textlength(text + "…", font=font) > max_w:
            text = text[:-1]
        text += "…"
    draw.text((text_x, URL_BAR_HEIGHT // 2), text, fill=URL_TEXT_COLOR, font=font, anchor="lm")

    out = io.BytesIO()
    banner.save(out, format="PNG")
    return out.getvalue()


# Grayscale standard deviation below which a screenshot counts as blank. A
# plain white or single-colour page is 0; one line of small text on white is
# about 2.5; a sparse synthetic chart page (header, four covers, text) is
# about 66, and a real Top 100 page has far more contrast than that.
BLANK_STDDEV = 2.0


def is_blank_screenshot(png_bytes):
    """True if the image is (nearly) one flat colour. An unreadable image is
    not called blank here (the banner step reports it)."""
    try:
        img = Image.open(io.BytesIO(png_bytes)).convert("L")
        return ImageStat.Stat(img).stddev[0] < BLANK_STDDEV
    except Exception:
        return False


META_BAR_HEIGHT = 28
META_BAR_BG = (241, 243, 244)
META_TEXT_COLOR = (32, 33, 36)


def add_meta_banner(png_bytes, category, captured_at):
    """Stamp a status line above the image showing category and capture time.

    Keeps that identifying info visible on the image itself even when the
    keyword sits below the fold and the visible viewport no longer shows the
    page's own category/breadcrumb.
    """
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    banner = Image.new("RGB", (img.width, img.height + META_BAR_HEIGHT), META_BAR_BG)
    banner.paste(img, (0, META_BAR_HEIGHT))
    draw = ImageDraw.Draw(banner)

    font = _load_font(14)
    text = (
        f"Category: {category or 'N/A'}    "
        f"Captured: {captured_at.strftime('%Y-%m-%d %H:%M:%S UTC')}"
    )
    draw.text((14, META_BAR_HEIGHT // 2), text, fill=META_TEXT_COLOR, font=font, anchor="lm")

    out = io.BytesIO()
    banner.save(out, format="PNG")
    return out.getvalue()


FILTERED_NAME_RE = re.compile(r"^rank(\d+)_")


def find_filtered_entries(drive_service, filtered_folder_id, key_slug):
    """Return [(file_id, rank), ...] of existing filtered entries for this book."""
    q = (
        f"'{filtered_folder_id}' in parents and trashed = false and "
        f"name contains '{_drive_quote(key_slug)}'"
    )
    entries = []
    page_token = None
    while True:
        kwargs = dict(
            q=q,
            fields="nextPageToken, files(id,name)",
            includeItemsFromAllDrives=True,
            supportsAllDrives=True,
            pageSize=100,
        )
        if page_token:
            kwargs["pageToken"] = page_token
        res = drive_service.files().list(**kwargs).execute(num_retries=READ_RETRIES)
        for f in res.get("files", []):
            m = FILTERED_NAME_RE.match(f["name"])
            if m and key_slug in f["name"]:
                entries.append((f["id"], int(m.group(1))))
        page_token = res.get("nextPageToken")
        if not page_token:
            return entries


def update_filtered_best(drive_service, filtered_folder_id, url, row, rank, ts, png):
    """Keep only the best (lowest) rank screenshot per URL in the filtered folder.

    Uploads the new best first and only then removes the old ones, so a failed
    upload never leaves the book without its previous best screenshot.
    Returns a short status string for the log.
    """
    # Keyed on the URL itself (not the sheet's label text) so a
    # category/country/keyword edit in the sheet can't orphan the
    # previous best-rank file for this book.
    url_key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
    readable = f"{slugify(row['category'])}_{slugify(row['country'])}_{slugify(row['keyword'])}"
    existing = find_filtered_entries(drive_service, filtered_folder_id, url_key)
    best_existing_rank = min((r for _, r in existing), default=None)
    if best_existing_rank is not None and rank >= best_existing_rank:
        # Two chunks running at once can each upload a "best" for the same
        # URL; keep one file at the best rank and remove the rest.
        keep = next(fid for fid, r in existing if r == best_existing_rank)
        for file_id, _ in existing:
            if file_id != keep:
                delete_from_drive(drive_service, file_id)
        return f"rank #{rank} not better than existing best #{best_existing_rank}; skipping filtered upload"
    filtered_name = f"rank{rank:04d}_{url_key}_{readable}_{ts}.png"
    new_id = upload_to_drive(drive_service, filtered_folder_id, filtered_name, png)
    for file_id, _ in existing:
        if file_id != new_id:
            delete_from_drive(drive_service, file_id)
    return f"uploaded to filtered (rank #{rank}, previous best {best_existing_rank})"


# ---------- Sheets ----------

def read_data_sheet(sheets_service, sheet_id, range_="A:D"):
    res = sheets_service.spreadsheets().values().get(
        spreadsheetId=sheet_id, range=range_
    ).execute(num_retries=READ_RETRIES)
    rows = res.get("values", [])
    out = []
    for row in rows[1:]:  # skip header
        row = (row + [""] * 4)[:4]
        category, url, country, keyword = (c.strip() for c in row)
        if url and keyword:
            out.append(
                {"category": category, "url": url, "country": country, "keyword": keyword}
            )
    return out


def unique_rows(rows):
    """Drop repeated rows (same URL and labels), keeping the first. Dispatch
    and run both use this, so chunk ranges point at the same rows."""
    seen = set()
    out = []
    for r in rows:
        key = row_suffix(r)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def load_rows(sheets_service, sheet_id):
    return unique_rows(read_data_sheet(sheets_service, sheet_id))


def get_sheet_title(sheets_service, sheet_id):
    meta = sheets_service.spreadsheets().get(
        spreadsheetId=sheet_id, fields="properties.title"
    ).execute(num_retries=READ_RETRIES)
    return meta["properties"]["title"]


def parse_run_hours(val):
    """Parse '2,4,...' into valid hours 0-23. 24 means midnight (0)."""
    hours = []
    for part in val.split(","):
        part = part.strip()
        if not part:
            continue
        h = int(part)
        if h == 24:
            h = 0
        if not 0 <= h <= 23:
            print(f"  run_hours: ignoring invalid hour {part}", file=sys.stderr, flush=True)
            continue
        if h not in hours:
            hours.append(h)
    return hours


def read_control_sheet(sheets_service, control_id):
    """Return (jobs, settings) where settings has run_hours and chunk_rows."""
    jobs_res = sheets_service.spreadsheets().values().get(
        spreadsheetId=control_id, range="Jobs!A:D"
    ).execute(num_retries=READ_RETRIES)
    jobs_rows = jobs_res.get("values", [])

    problems = []
    jobs = []
    for i, row in enumerate(jobs_rows[1:], start=2):
        row = (row + [""] * 4)[:4]
        sheet_url, start_str, stop_str, tz_str = (c.strip() for c in row)
        if not sheet_url:
            continue
        try:
            tz = ZoneInfo(tz_str) if tz_str else ZoneInfo("UTC")
            start = datetime.strptime(start_str, "%Y-%m-%d %H:%M").replace(tzinfo=tz)
            stop = datetime.strptime(stop_str, "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        except Exception as e:
            print(f"  Jobs row {i}: bad date/timezone ({public_text(e)})", file=sys.stderr, flush=True)
            problems.append(f"control Jobs row {i}: bad date or timezone (row skipped)")
            continue
        jobs.append(
            {
                "row": i,
                "sheet_id": extract_sheet_id(sheet_url),
                "start": start,
                "stop": stop,
                "tz": tz,
                "tz_str": tz_str or "UTC",
            }
        )

    settings = {"run_hours": list(DEFAULT_RUN_HOURS), "chunk_rows": DEFAULT_CHUNK_ROWS,
                "problems": problems}
    try:
        s_res = sheets_service.spreadsheets().values().get(
            spreadsheetId=control_id, range="Settings!A:B"
        ).execute(num_retries=READ_RETRIES)
        for srow in s_res.get("values", [])[1:]:
            if len(srow) < 2:
                continue
            key = srow[0].strip().lower()
            val = srow[1].strip()
            if not val:
                continue
            try:
                if key == "run_hours":
                    hours = parse_run_hours(val)
                    if hours:
                        settings["run_hours"] = hours
                    else:
                        print(f"::error::run_hours '{public_text(val)}' has no valid hour; using {settings['run_hours']}", flush=True)
                        problems.append("control Settings: run_hours has no valid hour (using defaults)")
                elif key == "chunk_rows":
                    settings["chunk_rows"] = min(MAX_CHUNK_ROWS, max(10, int(val)))
            except ValueError as e:
                print(f"  bad {key} value '{public_text(val)}': {public_text(e)}", file=sys.stderr, flush=True)
                problems.append(f"control Settings: bad value for {public_text(key, 40)} (using default)")
    except Exception as e:
        print(f"  could not read Settings tab (using defaults): {public_text(e)}", file=sys.stderr, flush=True)
        problems.append("control Settings tab unreadable (using defaults)")

    return jobs, settings


# ---------- dispatch ----------

def chunk_ranges(n_rows, chunk_rows):
    """[(start, end), ...] half-open row ranges covering n_rows."""
    return [(s, min(s + chunk_rows, n_rows)) for s in range(0, n_rows, chunk_rows)]


def encode_matrix_entry(sheet_id, subfolder_id, filtered_id, start, end, markers_id, hour_key):
    # Plain strings only: no braces or sheet titles in the job output, so
    # GitHub's secret masking can't match it and drop the whole matrix
    # ("Skip output 'matrix' since it may contain secret").
    return MATRIX_SEP.join(
        [sheet_id, subfolder_id, filtered_id, str(start), str(end), markers_id, hour_key]
    )


def decode_matrix_entry(entry):
    sheet_id, subfolder_id, filtered_id, start, end, markers_id, hour_key = entry.split(MATRIX_SEP)
    return sheet_id, subfolder_id, filtered_id, int(start), int(end), markers_id, hour_key


def local_hour_start(now_in_tz):
    return now_in_tz.replace(minute=0, second=0, microsecond=0)


def hour_key(now_in_tz):
    """Start of the job's local hour as a UTC instant, e.g. 20261102T1530Z
    for 21:00 in Asia/Kolkata. Used to mark finished chunks and to find
    screenshots already taken this hour."""
    return local_hour_start(now_in_tz).astimezone(timezone.utc).strftime("%Y%m%dT%H%MZ")


def hour_key_start(key):
    return datetime.strptime(key, "%Y%m%dT%H%MZ").replace(tzinfo=timezone.utc)


TS_PREFIX_LEN = len("YYYYMMDD-HHMMSS_")


def row_suffix(row):
    """File name of a row's screenshot without its timestamp prefix. Ends with
    a short hash of the URL, so two pages with the same labels never share a
    name, while a duplicate row (same URL and labels) does."""
    return (
        f"{slugify(row['category'])}_{slugify(row['country'])}_"
        f"{slugify(row['keyword'])}_{url_key(row['url'])}.png"
    )


def url_key(url):
    """Short hash of a row's URL: names screenshots and keys a row's error
    streak across result files, so reordering the sheet changes nothing."""
    return hashlib.sha1((url or "").encode("utf-8")).hexdigest()[:6]


def files_since(drive_service, folder_id, since_utc):
    """Names of all files in folder_id created since since_utc."""
    q = (
        f"'{folder_id}' in parents and trashed = false and "
        f"createdTime >= '{since_utc.strftime('%Y-%m-%dT%H:%M:%SZ')}'"
    )
    out = []
    page_token = None
    while True:
        kwargs = dict(
            q=q,
            fields="nextPageToken, files(name)",
            includeItemsFromAllDrives=True,
            supportsAllDrives=True,
            pageSize=1000,
        )
        if page_token:
            kwargs["pageToken"] = page_token
        res = drive_service.files().list(**kwargs).execute(num_retries=READ_RETRIES)
        out.extend(f["name"] for f in res.get("files", []))
        page_token = res.get("nextPageToken")
        if not page_token:
            return out


def taken_since(drive_service, folder_id, since_utc):
    """Name suffixes (see row_suffix) of screenshots in folder_id created
    since since_utc, so a re-run in the same hour skips rows already done."""
    return {n[TS_PREFIX_LEN:] for n in files_since(drive_service, folder_id, since_utc)
            if len(n) > TS_PREFIX_LEN}


def marker_name(sheet_id, hour_key_, start, end):
    return f"done_{sheet_id}_{hour_key_}_{start}-{end}"


def chunk_done(drive_service, markers_id, sheet_id, hour_key_, start, end):
    return find_file_by_name(drive_service, markers_id, marker_name(sheet_id, hour_key_, start, end)) is not None


def mark_chunk_done(drive_service, markers_id, sheet_id, hour_key_, start, end, summary):
    """Record in Drive that this chunk was done for this local hour, so a
    second trigger in the same hour (or a retry after another chunk failed)
    skips it instead of taking the same screenshots again."""
    write_marker(drive_service, markers_id, marker_name(sheet_id, hour_key_, start, end), summary)


def write_marker(drive_service, markers_id, name, text, description=None):
    media = MediaIoBaseUpload(io.BytesIO(text.encode("utf-8")), mimetype="text/plain", resumable=False)
    body = {"name": name, "parents": [markers_id]}
    if description is not None:
        body["description"] = description
    drive_service.files().create(
        body=body,
        media_body=media,
        fields="id",
        supportsAllDrives=True,
    ).execute()


RESULT_KEYS = ("found", "not_found", "blocked", "error", "skipped")


def result_name(sheet_id, hour_key_, start, end, unix_time):
    return f"result_{sheet_id}_{hour_key_}_{start}-{end}_{unix_time}"


# Drive documents no size limit for a file description; stay well under any
# plausible one. A full chunk (MAX_CHUNK_ROWS) needs about 3000 characters.
RESULT_MAX_CHARS = 8000


def write_result(drive_service, markers_id, sheet_id, hour_key_, start, end, outcomes, url_keys=None,
                 unix_time=None):
    """Record which rows of this chunk were found, not in the list, blocked,
    errored or skipped (row numbers only, compact JSON in the file's
    description) so the daily digest can report per row. url_keys
    ({"error": [...], "ok": [...]}, url_key hashes of the rows that errored or
    were blocked, and of the other rows with a result) lets later runs follow
    one URL's error streak; it is dropped if the text would get too long.
    unix_time stamps the name: the run's start time, so the gap between two
    runs does not depend on how long each took (default: now)."""
    data = {k: sorted(outcomes.get(k, [])) for k in RESULT_KEYS}
    if url_keys is not None:
        data["url_keys"] = {k: sorted(set(url_keys.get(k, []))) for k in ("error", "ok")}
        if len(json.dumps(data, separators=(",", ":"))) > RESULT_MAX_CHARS:
            del data["url_keys"]
    if unix_time is None:
        unix_time = int(time.time())
    write_marker(drive_service, markers_id, result_name(sheet_id, hour_key_, start, end, int(unix_time)),
                 "row outcomes are in this file's description",
                 json.dumps(data, separators=(",", ":")))


def results_since(drive_service, markers_id, sheet_id, since_utc):
    """Parsed result files of one book created since since_utc, as a list of
    (hour_key, outcomes), oldest first. Malformed files are ignored."""
    return [(r["hour"], r["outcomes"]) for r in read_results(drive_service, markers_id, sheet_id, since_utc)]


def _parse_url_keys(data):
    """(error keys, ok keys) of a result file; empty for old files or a bad value."""
    keys = data.get("url_keys")
    if not isinstance(keys, dict):
        return set(), set()
    out = []
    for k in ("error", "ok"):
        v = keys.get(k, [])
        out.append({x for x in v if isinstance(x, str)} if isinstance(v, list) else set())
    return out[0], out[1]


def read_results(drive_service, markers_id, sheet_id, since_utc):
    """Parsed result files of one book created since since_utc, oldest first
    (by the unix time at the end of the name, then the hour key), as dicts:
    hour, time, outcomes, error_keys, ok_keys. Malformed files are ignored;
    files without URL keys (older format) have empty key sets."""
    return read_history(drive_service, markers_id, sheet_id, since_utc)[0]


def alert_marker_name(sheet_id, unix_time):
    return f"alerted_{sheet_id}_{unix_time}"


def read_history(drive_service, markers_id, sheet_id, since_utc):
    """(results, alerts) of one book since since_utc from one Drive listing.
    results: see read_results. alerts: streak-alert markers, as dicts with
    time and keys (the URL keys that alert named), oldest first."""
    since_utc = since_utc.astimezone(timezone.utc)
    prefix = f"result_{sheet_id}_"
    alert_prefix = alert_marker_name(sheet_id, "")
    alerts = []
    q = (
        f"'{markers_id}' in parents and trashed = false and "
        f"createdTime >= '{since_utc.strftime('%Y-%m-%dT%H:%M:%SZ')}'"
    )
    out = []
    page_token = None
    while True:
        kwargs = dict(
            q=q,
            fields="nextPageToken, files(name, description)",
            includeItemsFromAllDrives=True,
            supportsAllDrives=True,
            pageSize=1000,
        )
        if page_token:
            kwargs["pageToken"] = page_token
        res = drive_service.files().list(**kwargs).execute(num_retries=READ_RETRIES)
        for f in res.get("files", []):
            name = f.get("name", "")
            if name.startswith(alert_prefix) and name[len(alert_prefix):].isdigit():
                try:
                    keys = json.loads(f.get("description") or "").get("keys", [])
                except (ValueError, AttributeError):
                    continue
                if isinstance(keys, list):
                    alerts.append({"time": int(name[len(alert_prefix):]),
                                   "keys": {k for k in keys if isinstance(k, str)}})
                continue
            if not name.startswith(prefix):
                continue
            hour = name[len(prefix):].split("_")[0]
            try:
                unix_time = int(name.rsplit("_", 1)[-1])
            except ValueError:
                unix_time = 0
            try:
                data = json.loads(f.get("description") or "")
                if not hour or not isinstance(data, dict):
                    continue
                outcomes = {}
                for k in RESULT_KEYS:
                    rows = data.get(k, [])
                    if not isinstance(rows, list) or not all(type(n) is int for n in rows):
                        raise ValueError(k)
                    outcomes[k] = rows
            except ValueError:
                continue
            error_keys, ok_keys = _parse_url_keys(data)
            out.append({"hour": hour, "time": unix_time, "outcomes": outcomes,
                        "error_keys": error_keys, "ok_keys": ok_keys})
        page_token = res.get("nextPageToken")
        if not page_token:
            out.sort(key=lambda r: (r["time"], r["hour"]))
            alerts.sort(key=lambda a: a["time"])
            return out, alerts


# How far back a run looks for a URL's earlier results (covers at least three
# runs even when run_hours has only one or two hours a day).
STREAK_LOOKBACK = timedelta(days=4)
# Results closer together than this are one throttle, not two runs: GitHub's
# own schedule sometimes fires minutes before the external trigger.
STREAK_MIN_GAP_S = 10 * 60


def streak_alert_keys(current_error_keys, history, alerts=(), now=None):
    """URL keys whose error streak reaches two with this run: the URL errored
    now and in the latest earlier result that contains it, but not in the one
    before that (or there is none). history is oldest first; results without
    the URL (other chunks, older-format files) are skipped. A longer streak
    stays quiet; a clean result resets it.

    With now (unix time), each counted result must be at least
    STREAK_MIN_GAP_S older than the run counted after it (this run first),
    so a burst of runs minutes apart counts once.

    alerts are earlier streak-alert markers. A key already alerted after its
    latest clean result stays quiet, even when the alerting run's own result
    file could not be written (history would then still look like a first
    error)."""
    out = set()
    for key in current_error_keys:
        seen = [r for r in history if key in r["error_keys"] or key in r["ok_keys"]]
        if now is None:
            chain = seen[::-1][:2]
        else:
            chain, last = [], now
            for r in reversed(seen):
                if last - r.get("time", 0) >= STREAK_MIN_GAP_S:
                    chain.append(r)
                    last = r.get("time", 0)
                    if len(chain) == 2:
                        break
        if not chain or key not in chain[0]["error_keys"]:
            continue
        if len(chain) >= 2 and key in chain[1]["error_keys"]:
            continue
        last_ok = max((r.get("time", 0) for r in seen if key in r["ok_keys"]), default=None)
        if any(key in a["keys"] and (last_ok is None or a["time"] > last_ok) for a in alerts):
            continue
        out.add(key)
    return out


def _row_list(rows):
    return ", ".join(str(n) for n in rows)


def _row_ranges(rows):
    """[3, 4, 5, 8] -> '3-5, 8'."""
    out = []
    for n in sorted(rows):
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


def row_digest_lines(title, results, n_rows=0):
    """Digest text for one book from its result files: (text appended to the
    count line, list of separate lines: warnings, then a plain note for rows
    of the sheet that no run recorded any result for)."""
    hours = {h for h, _ in results}
    runs = len(hours)
    per_row = {}  # row -> {outcome: set of hours}
    for hour, outcomes in results:
        for k, rows in outcomes.items():
            for n in rows:
                per_row.setdefault(n, {}).setdefault(k, set()).add(hour)
    read = {n for n, o in per_row.items() if o.get("found") or o.get("skipped")}
    never_found = {n for n in per_row if n not in read}
    not_listed = sorted(n for n in never_found if per_row[n].get("not_found"))
    never_read = sorted(n for n in never_found if per_row[n].get("blocked") and not per_row[n].get("not_found"))
    blocked = sorted(n for n in per_row if per_row[n].get("blocked") and n not in never_read)
    text = f" over {runs} runs."
    if not_listed:
        listed_runs = {n: len(per_row[n]["not_found"]) for n in not_listed}
        label = "all runs" if all(c == runs for c in listed_runs.values()) else "some runs"
        text += f" Not in the list ({label}): rows {_row_list(not_listed)}."
    if blocked:
        text += " Blocked at least once: " + ", ".join(
            f"row {n} ({len(per_row[n]['blocked'])} of {runs} runs)" for n in blocked) + "."
    warnings = []
    if never_read:
        all_blocked = all(len(per_row[n]["blocked"]) == runs for n in never_read)
        how = f"blocked in all {runs} runs" if all_blocked else f"blocked, never read in {runs} runs"
        warnings.append(f":warning: {title}: page never read ({how}): rows {_row_list(never_read)}")
    latest = {}  # row -> True if its latest outcome was an error or a block
    for _hour, outcomes in results:  # oldest first
        for k, rows in outcomes.items():
            for n in rows:
                latest[n] = k in ("error", "blocked")
    still_failing = sorted(n for n, bad in latest.items() if bad and n not in never_read)
    if still_failing:
        warnings.append(f":warning: {title}: still failing at the latest check: rows {_row_list(still_failing)}")
    no_result = [n for n in range(1, n_rows + 1) if n not in per_row]
    if no_result:
        warnings.append(f"No result recorded for row{'s' if len(no_result) > 1 else ''} {_row_ranges(no_result)}.")
    return text, warnings


# ---------- daily digest ----------

DIGEST_TZ = ZoneInfo("Asia/Kolkata")
DIGEST_HOUR = 9  # first dispatch at or after 09:00 IST posts the digest
DIGEST_ALERT_AFTER = timedelta(hours=48)
DIGEST_MAX_SECONDS = 90  # skip the remaining books once the digest has run this long


def expected_runs(job, run_hours, now_utc):
    """How many of the job's run-hours inside its window have already finished
    in the last 24 h. The current local hour is not counted: its screenshots
    are taken after the dispatch that posts the digest."""
    count = 0
    for k in range(1, 24):
        t = local_hour_start(now_utc.astimezone(job["tz"])) - timedelta(hours=k)
        if t.hour in run_hours and job["start"] <= t <= job["stop"] and t > now_utc - timedelta(hours=24):
            count += 1
    return count


def window_start_key(start):
    """A job window's start in UTC, as used in marker names."""
    return start.astimezone(timezone.utc).strftime("%Y%m%dT%H%MZ")


def found_marker_name(sheet_id, start):
    """Marker written once a book window has had any screenshot."""
    return f"found_{sheet_id}_{window_start_key(start)}"


def _ranked_since(drive_service, markers_id, folder_id, sheet_id, since_utc, found_marker=None):
    """True if the book has had any screenshot since since_utc: the given
    found marker (if any), a file in its folder, or a found or skipped row
    in a result. Read only. On a Drive error it warns and returns False
    (flag), since missing a never-found book costs more than one extra line."""
    try:
        if found_marker and find_file_by_name(drive_service, markers_id, found_marker):
            return True
        if folder_id and files_since(drive_service, folder_id, since_utc):
            return True
        results = results_since(drive_service, markers_id, sheet_id, since_utc)
        return any(o.get("found") or o.get("skipped") for _, o in results)
    except Exception as e:
        print(f"::warning::digest: sheet {sheet_id[:8]} history since {since_utc} could not be read "
              f"({public_text(e)})", flush=True)
        return False


def _ranked_since_start(drive_service, markers_id, folder_id, job):
    """True if the book has had any screenshot since its window started.
    The peak is what matters, so a book that ranked and then dropped off is
    not flagged again by the "never ranked" warning - see _digest_book_line
    for the separate, quieter check for one that goes silent after that."""
    sheet_id = job["sheet_id"]
    start_utc = job["start"].astimezone(timezone.utc)
    return _ranked_since(drive_service, markers_id, folder_id, sheet_id, start_utc,
                         found_marker_name(sheet_id, job["start"]))


def _digest_book_line(drive_service, sheets_service, drive_folder_id, markers_id, job, run_hours,
                      now_utc, since):
    """One book's digest content: (notable, line, warnings, minimal). `line`
    and `warnings` are the full detail, exactly as before this book had a
    quiet-day option; `minimal` is the one-line, no-detail form shown
    instead when `notable` is false. notable is true for a warning, "no
    screenshots yet", or an operational problem (sheet/Drive unreadable,
    time limit) - the cases where a look might be worth it; a book that is
    just ticking along (found rows, ordinary not-yet-ranked rows, a block
    that already recovered) is not notable, even though `line` still has
    the real detail, so callers that want it (tests, mainly) still can."""
    tag = job["sheet_id"][:8]
    try:
        title = get_sheet_title(sheets_service, job["sheet_id"])
        n_rows = len(load_rows(sheets_service, job["sheet_id"]))
    except Exception as e:
        print(f"::warning::digest: sheet {tag} could not be read ({public_text(e)})", flush=True)
        return True, f"sheet {tag}: could not check", [], None
    try:
        # find only: a book never dispatched has no folder yet, and the digest must not create one
        folder_id = find_subfolder(drive_service, drive_folder_id, title)
        saved = len(files_since(drive_service, folder_id, since)) if folder_id else 0
    except Exception as e:
        print(f"::warning::digest: sheet {tag} could not be checked ({public_text(e)})", flush=True)
        return True, f"{title}: could not check", [], None
    detail, warnings = "", []
    try:
        results = results_since(drive_service, markers_id, job["sheet_id"], since)
        if results:
            detail, warnings = row_digest_lines(title, results, n_rows)
    except Exception as e:
        print(f"::warning::digest: sheet {tag} row results could not be read ({public_text(e)})", flush=True)
    line = f"{title}: {saved} screenshots saved in the last 24 h" + (detail or "")
    zero_expected = n_rows > 0 and saved == 0 and expected_runs(job, run_hours, now_utc) > 0
    ever_ranked = zero_expected and _ranked_since_start(drive_service, markers_id, folder_id, job)
    if zero_expected and now_utc - job["start"] > DIGEST_ALERT_AFTER and not ever_ranked:
        line = f":warning: {line} - NO screenshots yet"
    notable = bool(warnings) or line.startswith(":warning:")
    if not notable and zero_expected and ever_ranked:
        # Ranked before, now quiet: not an alert (a book dropping off the
        # charts after ranking needs none - decision 0003) but still worth
        # seeing rather than hidden behind an "all okay" day once it has
        # gone a full 48 h without ranking at all (owner, 2026-12-04:
        # Control 2's windows run tight to the real promo, no slack, so
        # this can't linger as noise once the window itself closes).
        quiet_since = now_utc - DIGEST_ALERT_AFTER
        if not _ranked_since(drive_service, markers_id, folder_id, job["sheet_id"], quiet_since):
            notable = True
    minimal = f"*{title}*: all okay, {saved} screenshots saved in the last 24 h."
    return notable, line, warnings, minimal


def post_daily_digest(drive_service, sheets_service, drive_folder_id, jobs, run_hours, now_utc,
                      max_seconds=DIGEST_MAX_SECONDS, clock=time.monotonic):
    """Post one Slack message per IST day, but only when at least one open
    book has something worth a look (see _digest_book_line); an all-okay
    book gets one bold line instead of its full detail, and a day where
    every open book is all-okay posts nothing at all (owner decision,
    2026-12-04: no action means no interruption - see decision 0004 in the
    private notes repo).
    Returns True if a message went out. Raises on Drive/Sheets errors; the
    caller decides that a digest failure never stops dispatch."""
    now_ist = now_utc.astimezone(DIGEST_TZ)
    if now_ist.hour < DIGEST_HOUR:
        return False
    open_jobs = []
    seen = set()
    for job in jobs:
        if job["start"] <= now_utc <= job["stop"] and job["sheet_id"] not in seen:
            seen.add(job["sheet_id"])
            open_jobs.append(job)
    if not open_jobs:
        return False
    markers_id = find_or_create_subfolder(drive_service, drive_folder_id, MARKERS_FOLDER)
    marker = f"digest_{now_ist.strftime('%Y%m%d')}"
    if find_file_by_name(drive_service, markers_id, marker):
        return False
    since = now_utc - timedelta(hours=24)
    started = clock()
    lines = []
    any_notable = False
    for job in open_jobs:
        tag = job["sheet_id"][:8]
        if clock() - started > max_seconds:
            lines.append(f"sheet {tag}: skipped (digest time limit)")
            any_notable = True
            continue
        notable, line, warnings, minimal = _digest_book_line(
            drive_service, sheets_service, drive_folder_id, markers_id, job, run_hours, now_utc, since)
        if notable:
            any_notable = True
            lines.append(line)
            lines.extend(warnings)
        else:
            lines.append(minimal)
    if not any_notable:
        return False  # nothing worth a look: no Slack message, no marker
    if not notify_slack("Daily screenshot digest\n" + "\n".join(lines)):
        return False  # not marked, so the next trigger tries again
    try:
        write_marker(drive_service, markers_id, marker, now_ist.isoformat())
    except Exception as e:
        print(f"::warning::digest marker not written ({public_text(e)}); it may repeat today", flush=True)
    return True


STILL_NOT_FOUND_AFTER = timedelta(hours=48)


def post_still_not_found(drive_service, sheets_service, drive_folder_id, jobs, now_utc,
                         max_seconds=DIGEST_MAX_SECONDS, clock=time.monotonic):
    """One Slack warning per book window that is open, started at least 48 h
    ago, has result files saying its keyword was not in the list, and has no
    screenshot since its start (no found or skipped row in any result, no
    file in its folder). Markers are keyed by sheet id and the window's start
    (UTC, like hour_key), so a sheet reused for a later promo is checked
    afresh: stillnotfound_<sheet>_<start> once the warning went out, and
    found_<sheet>_<start> once the book had any screenshot, so later
    dispatches skip it without reading its results. Returns how many
    warnings went out. Errors for one book only warn; the caller also keeps
    dispatch safe from the rest. Books left when max_seconds is used up are
    checked by the next dispatch, so a slow Drive never pushes dispatch past
    its job timeout."""
    sent = 0
    seen = set()
    markers_id = None
    started = clock()
    for job in jobs:
        sheet_id = job["sheet_id"]
        if sheet_id in seen or not (job["start"] <= now_utc <= job["stop"]):
            continue
        if now_utc - job["start"] < STILL_NOT_FOUND_AFTER:
            continue
        seen.add(sheet_id)
        if clock() - started > max_seconds:
            print("::warning::still-not-found check hit its time limit; the rest wait for the next dispatch",
                  flush=True)
            break
        try:
            if markers_id is None:
                markers_id = find_or_create_subfolder(drive_service, drive_folder_id, MARKERS_FOLDER)
            start_utc = job["start"].astimezone(timezone.utc)
            marker = f"stillnotfound_{sheet_id}_{window_start_key(start_utc)}"
            found_marker = found_marker_name(sheet_id, start_utc)
            if find_file_by_name(drive_service, markers_id, found_marker):
                continue
            if find_file_by_name(drive_service, markers_id, marker):
                continue

            def mark_found():
                try:
                    write_marker(drive_service, markers_id, found_marker, now_utc.isoformat())
                except Exception as e:
                    print(f"::warning::found marker for sheet {sheet_id[:8]} not written "
                          f"({public_text(e)})", flush=True)

            results = results_since(drive_service, markers_id, sheet_id, start_utc)
            if any(o.get("found") or o.get("skipped") for _, o in results):
                mark_found()
                continue
            if not any(o.get("not_found") for _, o in results):
                continue  # nothing says "not in the list" (no runs yet, or only errors)
            title = get_sheet_title(sheets_service, sheet_id)
            folder_id = find_subfolder(drive_service, drive_folder_id, title)
            if folder_id and files_since(drive_service, folder_id, start_utc):
                mark_found()
                continue
            if not notify_slack(f":warning: {title}: not found on any chart 48 h after its start; "
                                f"check the sheet's keywords and URLs (Top 100 Free, tf=1)."):
                continue  # not marked, so the next dispatch tries again
            sent += 1
            try:
                write_marker(drive_service, markers_id, marker, now_utc.isoformat())
            except Exception as e:
                print(f"::warning::still-not-found marker for sheet {sheet_id[:8]} not written "
                      f"({public_text(e)}); it may repeat", flush=True)
        except Exception as e:
            print(f"::warning::still-not-found check: sheet {sheet_id[:8]} could not be checked "
                  f"({public_text(e)})", flush=True)
    return sent


def late_entry_marker_name(sheet_id, start):
    """Marker written the first time a book window is dispatched at all."""
    return f"lateentry_{sheet_id}_{window_start_key(start)}"


# A book row added after its start time loses the hourly proof of the hours
# already gone, and nobody would notice. One missed run is routine (the row
# was added mid-hour, or one trigger was late), so the alert needs at least
# two scheduled runs to have been lost. Counting run-hours, not clock hours,
# keeps a sheet with sparse run_hours (e.g. 09 and 19) from false-alarming
# when nothing was ever due in between.
LATE_ENTRY_MISSED_RUNS = 2
LATE_ENTRY_SCAN_HOURS = 24 * 14  # enough to reach the threshold; bounds the loop


def missed_runs(job, run_hours, now_in_tz):
    """Scheduled runs of this window that came and went before now (the
    current hour is not counted: it is being dispatched). Stops counting at
    LATE_ENTRY_MISSED_RUNS."""
    # Rounded to the job's own LOCAL hour, not a UTC one - a fixed offset
    # like Asia/Kolkata's +5:30 would otherwise round up at :30 past the
    # local hour instead of :00, wrongly counting (or missing) a run-hour
    # that hadn't (or had) actually passed yet. Same rounding expected_runs
    # already uses.
    t = local_hour_start(job["start"].astimezone(job["tz"]))
    if t < job["start"]:
        t += timedelta(hours=1)
    end = local_hour_start(now_in_tz)
    stop = job["stop"]
    count = 0
    for _ in range(LATE_ENTRY_SCAN_HOURS):
        if t >= end or t > stop:
            break
        if t.hour in run_hours:
            count += 1
            if count >= LATE_ENTRY_MISSED_RUNS:
                break
        t += timedelta(hours=1)
    return count


def check_late_entry(drive_service, markers_id, folder_id, job, title, now_in_tz, run_hours):
    """On a book window's first dispatch, warn once in Slack if its start
    time was already well past (see LATE_ENTRY_MISSED_RUNS), so a row added
    late is noticed instead of silently losing hours of proof. A marker per
    window (sheet + start) is written either way, so later dispatches skip
    the check; a sheet reused for a later promo has a new start and is
    checked afresh. Never raises: it must not block dispatch. Like the digest
    checks it fails toward noise: if the marker cannot be read the check
    still runs, and a failed Slack post leaves no marker so the next
    dispatch tries again. Edge: if an earlier marker write failed, a window
    that was already running would look new, so it counts as late only when
    no result or screenshot exists since its start."""
    sheet_id = job["sheet_id"]
    try:
        marker = late_entry_marker_name(sheet_id, job["start"])
        try:
            if find_file_by_name(drive_service, markers_id, marker):
                return
        except Exception as e:
            print(f"::warning::late-entry check: sheet {sheet_id[:8]} marker could not be read "
                  f"({public_text(e)})", flush=True)
        if missed_runs(job, run_hours, now_in_tz) >= LATE_ENTRY_MISSED_RUNS:
            start_utc = job["start"].astimezone(timezone.utc)
            try:
                running = bool(results_since(drive_service, markers_id, sheet_id, start_utc)
                               or (folder_id and files_since(drive_service, folder_id, start_utc)))
            except Exception:
                running = False
            if not running:
                hours = int((now_in_tz - job["start"]).total_seconds() // 3600)
                if not notify_slack(
                        f":warning: {title}: added {hours} h after its start time, so the hourly proof of "
                        f"those hours cannot be recovered. Check the start time in the control sheet "
                        f"if it is wrong."):
                    return  # no marker, so the next dispatch tries again
        try:
            write_marker(drive_service, markers_id, marker, now_in_tz.isoformat())
        except Exception as e:
            print(f"::warning::late-entry marker for sheet {sheet_id[:8]} not written "
                  f"({public_text(e)}); it may be checked again", flush=True)
    except Exception as e:
        print(f"::warning::late-entry check: sheet {sheet_id[:8]} could not be checked "
              f"({public_text(e)})", flush=True)


def cmd_dispatch():
    output_path = os.environ.get("GITHUB_OUTPUT")
    active = []
    problems = []

    written = []

    def write_outputs():
        if written:
            return  # outputs are written once, before the digest; finally must not repeat them
        written.append(True)
        # Matrix must always have at least one entry, otherwise GitHub Actions
        # errors on strategy expansion. Use a sentinel when there's no work.
        matrix_value = active if active else ["__noop__"]
        has_jobs = "true" if active else "false"
        payload = json.dumps(matrix_value)
        if output_path:
            with open(output_path, "a", encoding="utf-8") as f:
                f.write(f"matrix={payload}\n")
                f.write(f"has_jobs={has_jobs}\n")
                f.write(f"problems={'true' if problems else 'false'}\n")
        print(f"Matrix entries: {len(active)}", flush=True)

    try:
        control_id = os.environ.get("CONTROL_SHEET_ID", "").strip()
        drive_folder_id = os.environ.get("DRIVE_FOLDER_ID", "").strip()
        if not control_id:
            raise RuntimeError("CONTROL_SHEET_ID env var is empty or missing")
        if not drive_folder_id:
            raise RuntimeError("DRIVE_FOLDER_ID env var is empty or missing")

        creds = get_credentials()
        sheets_service = build("sheets", "v4", credentials=creds, cache_discovery=False)
        drive_service = build("drive", "v3", credentials=creds, cache_discovery=False)

        jobs, settings = read_control_sheet(sheets_service, control_id)
        problems.extend(settings.get("problems", []))
        run_hours = settings["run_hours"]
        print(f"Run hours: {run_hours}; chunk rows: {settings['chunk_rows']}", flush=True)
        print(f"Jobs in control sheet: {len(jobs)}", flush=True)

        due = []
        for job in jobs:
            now_in_tz = datetime.now(job["tz"])
            in_window = job["start"] <= now_in_tz <= job["stop"]
            hour_ok = now_in_tz.hour in run_hours
            if not (in_window and hour_ok):
                print(
                    f"  skip row {job['row']} ({job['sheet_id'][:8]}) "
                    f"now={now_in_tz.strftime('%Y-%m-%d %H:%M')} {job['tz_str']}, "
                    f"start={job['start'].strftime('%Y-%m-%d %H:%M')}, "
                    f"stop={job['stop'].strftime('%Y-%m-%d %H:%M')}, "
                    f"in_window={in_window}, hour_in_run_hours={hour_ok}",
                    flush=True,
                )
                continue
            due.append((job, hour_key(now_in_tz)))

        force = os.environ.get("FORCE_RERUN", "").strip().lower() == "true"
        markers_id = None
        if due:
            markers_id = find_or_create_subfolder(drive_service, drive_folder_id, MARKERS_FOLDER)
        seen = set()
        # Logs are public while the repo is public: they name sheets by an id
        # prefix only, never by title (client and book names). Slack gets titles.
        titles = {}
        for job, hkey in due:
            tag = job["sheet_id"][:8]
            if job["sheet_id"] in seen:
                print(f"  skip row {job['row']}: sheet already dispatched by another row", flush=True)
                continue
            seen.add(job["sheet_id"])
            try:
                title = get_sheet_title(sheets_service, job["sheet_id"])
                n_rows = len(load_rows(sheets_service, job["sheet_id"]))
            except Exception as e:
                print(f"  row {job['row']}: cannot read sheet ({public_text(e)})", file=sys.stderr, flush=True)
                problems.append(f"control row {job['row']}: cannot read data sheet")
                continue
            try:
                subfolder_id = find_or_create_subfolder(drive_service, drive_folder_id, title)
                filtered_subfolder_id = find_or_create_subfolder(
                    drive_service, drive_folder_id, f"{title} filtered"
                )
            except Exception as e:
                print(f"  row {job['row']} ({tag}): cannot create subfolder ({public_text(e)})", file=sys.stderr, flush=True)
                problems.append(f"sheet {tag}: cannot create Drive folder")
                titles[tag] = title
                continue
            check_late_entry(drive_service, markers_id, subfolder_id, job, title,
                             datetime.now(job["tz"]), run_hours)
            if n_rows == 0:
                problems.append(f"sheet {tag}: no rows with both URL and keyword")
                titles[tag] = title
                continue
            ranges = chunk_ranges(n_rows, settings["chunk_rows"])
            skipped = 0
            for start, end in ranges:
                if not force and chunk_done(drive_service, markers_id, job["sheet_id"], hkey, start, end):
                    skipped += 1
                    continue
                active.append(
                    encode_matrix_entry(job["sheet_id"], subfolder_id, filtered_subfolder_id,
                                        start, end, markers_id, hkey)
                )
            if skipped:
                print(f"  sheet {tag}: {skipped} chunk(s) already done this hour ({hkey}); skipped", flush=True)
            print(
                f"  ACTIVE: sheet {tag} ({n_rows} rows, {len(ranges)} chunks) -> {subfolder_id} "
                f"| filtered -> {filtered_subfolder_id}",
                flush=True,
            )

        if len(active) > MAX_MATRIX_JOBS:
            problems.append(
                f"{len(active)} chunks exceed GitHub's {MAX_MATRIX_JOBS}; raise chunk_rows"
            )
            del active[MAX_MATRIX_JOBS:]

        # Outputs first: a slow digest must never cost the hour's matrix.
        write_outputs()
        try:
            post_daily_digest(drive_service, sheets_service, drive_folder_id, jobs,
                              run_hours, datetime.now(timezone.utc))
        except Exception as e:
            print(f"::warning::daily digest failed ({public_text(e)})", flush=True)
        try:
            post_still_not_found(drive_service, sheets_service, drive_folder_id, jobs,
                                 datetime.now(timezone.utc))
        except Exception as e:
            print(f"::warning::still-not-found check failed ({public_text(e)})", flush=True)

        print(f"Active chunks to dispatch: {len(active)}", flush=True)
        if problems:
            print("::error::Screenshot dispatch problems: " + "; ".join(problems), flush=True)
            names = "; ".join(f"{k} = {v}" for k, v in titles.items())
            notify_slack(":warning: Screenshot dispatch problems: " + "; ".join(problems)
                         + (f" ({names})" if names else ""))
            if not active:
                # Work was due but nothing could be dispatched: fail so the
                # run shows red instead of passing with no screenshots.
                raise RuntimeError("work was due but none could be dispatched: " + "; ".join(problems))
    except Exception as e:
        notify_slack(f":rotating_light: Screenshot dispatch failed: {e}")
        raise
    finally:
        write_outputs()


# ---------- run ----------

# Finds the "#N" rank badge belonging to the matched book by walking up from
# its DOM element until an ancestor's text contains exactly one such badge.
# Structure-agnostic (no dependence on Amazon's auto-generated CSS class
# names) since it keys off ancestor scope narrowing to a single badge rather
# than a specific selector.
_RANK_BADGE_JS = """
(el) => {
    const rx = /#\\s?\\d{1,4}\\b/g;
    let cur = el;
    for (let i = 0; i < 20 && cur; i++) {
        const matches = (cur.innerText || '').match(rx) || [];
        if (matches.length === 1) return matches[0];
        if (matches.length > 1) return null;
        cur = cur.parentElement;
    }
    return null;
}
"""


async def extract_rank(page, keyword):
    try:
        matched_text = await page.get_by_text(keyword_pattern(keyword)).first.evaluate(_RANK_BADGE_JS)
    except Exception:
        return None
    if not matched_text:
        return None
    digits = re.sub(r"\D", "", matched_text)
    return int(digits) if digits else None


_QUOTE_MAP = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'", "\u02bc": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"', "\u2033": '"',
})


def normalize_text(text):
    """Lower-case and turn curly quotes into straight ones, so a keyword typed
    with one style still matches a page that uses the other."""
    return (text or "").translate(_QUOTE_MAP).lower()


def normalize_for_matching(text):
    """normalize_text plus any whitespace run (line break, non-breaking or
    narrow space, double space) as one space, like keyword_pattern."""
    return re.sub(r"\s+", " ", normalize_text(text)).strip()


def _normalize_lines(text):
    """normalize_text plus any run of whitespace other than a line break
    (nbsp, narrow space, tab, double space) as one space. Line breaks stay,
    without spaces around them, so a match cannot span two lines (the end of
    one title and the start of the next line)."""
    text = re.sub(r"[^\S\n]+", " ", normalize_text(text))
    return re.sub(r" ?\n ?", "\n", text)


_LINE_BREAKS = re.compile(r"[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def keyword_in_text(keyword, body_text):
    """True when the keyword is on one line of the page text. Any whitespace
    run in the keyword (a line break too) counts as one space. A keyword
    that itself contains a line break may also match across page lines (any
    whitespace run as one space), as it did before line-bounded matching.
    Whenever this is True, keyword_pattern also matches, so the locator
    finds the text."""
    kw = normalize_for_matching(keyword)
    if kw in _normalize_lines(body_text):
        return True
    return bool(_LINE_BREAKS.search(keyword or "")) and kw in normalize_for_matching(body_text)


def keyword_pattern(keyword):
    """Regex for Playwright's get_by_text that treats curly and straight
    quotes as the same character. Whitespace is any run (it is looser than
    keyword_in_text, which keeps line breaks as boundaries, so a text match
    always has a locator match)."""
    out = []
    for ch in normalize_text(keyword):
        if ch == "'":
            out.append("['\u2018\u2019\u201a\u201b\u2032\u02bc]")
        elif ch == '"':
            out.append('["\u201c\u201d\u201e\u201f\u2033]')
        elif ch.isspace():
            # Like get_by_text(str): any run of whitespace (line break, nbsp,
            # double spaces) matches. Adjacent whitespace chars collapse.
            if not out or out[-1] != r"\s+":
                out.append(r"\s+")
        else:
            out.append(re.escape(ch))
    return re.compile("".join(out), re.I)


# Hyphen variants (hyphen, non-breaking hyphen, figure dash, en dash, minus)
# read as "-" when looking for block page text.
_HYPHEN_MAP = str.maketrans({c: "-" for c in "\u2010\u2011\u2012\u2013\u2212\ufe63\uff0d"})


def _normalize_for_block_check(text):
    """normalize_for_matching after NFC (so a decomposed umlaut equals the
    composed one) and with hyphen variants as "-". Only for block markers:
    keyword matching keeps its own normalization, which keyword_pattern mirrors."""
    text = unicodedata.normalize("NFC", text or "").translate(_HYPHEN_MAP)
    return normalize_for_matching(text)


_BLOCKED_MARKERS_NORM = tuple(_normalize_for_block_check(m) for m in BLOCKED_MARKERS)


def is_blocked_page(body_text):
    low = _normalize_for_block_check(body_text)
    return any(m in low for m in _BLOCKED_MARKERS_NORM)


def looks_like_ranked_list(body_text):
    """Bestseller pages show rank badges like '#1' and '#2'."""
    return len(re.findall(r"#\s?\d{1,3}\b", body_text or "")) >= 2


def is_allowed_url(url):
    """Only public web pages: http(s), not localhost or private addresses."""
    url = (url or "").strip()
    if "\\" in url:
        return False  # browsers read a backslash as a slash
    m = re.match(r"^https?://(?:[^/\s@]*@)?(\[[^\]]+\]|[^/\s:?#]+)", url, re.I)
    if not m:
        return False
    host = m.group(1).lower().strip("[]").rstrip(".")
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".internal"):
        return False
    import ipaddress
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    # Numbers-only hosts (2130706433, 0x7f.1, 127.1) are other spellings of
    # IP addresses that browsers accept; no real site is named that way.
    if re.fullmatch(r"(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+)){0,3}", host):
        return False
    return True


class RowError(Exception):
    """A row could not be processed (blocked, load failure, upload failure)."""


class BlockedError(RowError):
    """The site served its block/throttle page instead of the list."""


# English-only locales for regional hosts. Amazon shows a "click the button
# below to continue shopping" page to a default browser on these hosts; a
# context whose locale matches the host plus an English Accept-Language header
# loads the real page. Other hosts get a plain viewport-only context.
HOST_LOCALES = {"ca": "en-CA", "co.uk": "en-GB", "com.au": "en-AU", "in": "en-IN", "sg": "en-SG",
                 "de": "en-DE", "fr": "en-FR", "nl": "en-NL", "it": "en-IT", "es": "en-ES"}
ACCEPT_LANGUAGE = {"Accept-Language": "en-US,en;q=0.9"}

# Markets with documented, accepted residual blocking even with the matching
# locale header (owner decision: no Slack ping when no action would follow
# from it): see docs/research/2026-12-03-german-block-rate-check.md (private
# notes repo). A streak alert is suppressed - never sent, logged instead -
# only when it is exactly one row, that row is still blocked (not some other
# error: a Drive/selector/upload bug on this market is not the documented
# pattern), and its market is in this set. Two or more rows together, or any
# row outside this set, still alert: a wider outage on an "expected" market
# is not the baseline either, and still costs proof worth acting on. The
# daily digest keeps reporting every blocked row regardless, suppressed or
# not - this only controls the real-time ping.
EXPECTED_BLOCK_LOCALES = {"en-DE"}


def locale_for_host(host):
    """Locale for a mapped English host (e.g. www.<site>.ca -> en-CA), else None."""
    host = (host or "").lower().rstrip(".")
    for suffix in sorted(HOST_LOCALES, key=len, reverse=True):
        if host.endswith("." + suffix):
            return HOST_LOCALES[suffix]
    return None


def _row_locale(url):
    try:
        return locale_for_host(urlsplit(url or "").hostname)
    except ValueError:
        return None


async def _load(page, url):
    await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    await page.wait_for_timeout(POST_LOAD_WAIT_MS)
    return await asyncio.wait_for(
        page.evaluate("() => document.body ? document.body.innerText : ''"), EVAL_TIMEOUT_S
    )


async def _click_continue(page):
    """Click the first visible "continue shopping" element. False if none."""
    try:
        btn = page.locator(CONTINUE_SELECTOR).locator("visible=true").first
        await btn.click(timeout=5000)
        return True
    except Exception:
        return False


async def _load_clearing_block(page, url):
    """Load the URL; if Amazon shows its soft block, click through and reload
    the original URL (up to CLICK_CYCLES times). Returns the last page text."""
    body_text = await _load(page, url)
    for cycle in range(CLICK_CYCLES):
        if not is_blocked_page(body_text) or not await _click_continue(page):
            break
        print(f"  click-through: clicked continue ({cycle + 1} of {CLICK_CYCLES}), reloading", flush=True)
        await page.wait_for_timeout(POST_CLICK_WAIT_MS)
        body_text = await _load(page, url)
        print("  click-through: " + ("still blocked after click" if is_blocked_page(body_text)
                                     else "block cleared after click"), flush=True)
    return body_text


# Words whose presence hints at why a page is not a ranked list. Only which
# hints matched is logged, never page text: the log is public and page text
# can name a client's book or author (e.g. after a redirect).
DIAGNOSTIC_HINTS = (
    "captcha", "robot", "cookie", "sorry", "entschuldigung", "404", "not found",
    "sign in", "anmelden", "continue shopping", "weiter shoppen", "best sellers",
    "bestseller", "currently unavailable", "no results",
)


# First URL path parts the diagnostic may print. Anything else (a product
# page's title/author slug, for one) prints as "other".
DIAGNOSTIC_PATH_PARTS = frozenset({"gp", "zgbs", "dp", "s", "errors", "ap"})


def _diagnostic_where(url):
    """'host/first-path-part' for the public log: the host only (no
    userinfo or port), and the path part only from DIAGNOSTIC_PATH_PARTS."""
    try:
        parts = urlsplit(str(url or ""))
        host = parts.hostname or ""
    except ValueError:
        return "unknown"
    if parts.scheme not in ("http", "https") or not host:
        return "unknown"
    host = re.sub(r"[^a-z0-9.-]", "", host)[:60]
    first = parts.path.lstrip("/").split("/", 1)[0]
    if not first:
        return host + "/"
    return host + "/" + (first if first in DIAGNOSTIC_PATH_PARTS else "other")


async def _print_page_diagnostic(page, keyword, body_text):
    """Log non-identifying facts about an unexpected page (store host, first
    path part from an allow-list, text length, rank-badge count, matched hint
    words) so its cause shows in the public run log. No page text, title or
    IDs. Never raises."""
    try:
        try:
            url = await asyncio.wait_for(page.evaluate("() => location.href"), EVAL_TIMEOUT_S)
        except Exception:
            url = ""
        where = _diagnostic_where(url)
        text = normalize_text(body_text or "")
        hints = [h for h in DIAGNOSTIC_HINTS if h in text]
        badges = len(re.findall(r"#\s?\d{1,3}\b", body_text or ""))
        print(f"  diagnostic: at={where} chars={len(body_text or '')} rank_badges={badges} "
              f"hints={','.join(hints) or 'none'}", flush=True)
    except Exception:
        pass


async def process_row(page, row, drive_service, drive_folder_id, filtered_folder_id, sheet_label):
    """Returns True if a screenshot was uploaded, False if the keyword was not
    on the page. Raises RowError when the row could not be checked."""
    url = row["url"]
    keyword = row["keyword"]
    print(f"[{sheet_label}] {row['category'][:60]} / {row['country']}", flush=True)

    if not is_allowed_url(url):
        raise RowError("not an http(s) URL (check the sheet's URL column)")

    try:
        body_text = await _load_clearing_block(page, url)
        if is_blocked_page(body_text):
            print("  blocked/throttled by the site; retrying once in 20 s", flush=True)
            await page.wait_for_timeout(20000)
            body_text = await _load(page, url)  # plain: clicks here would push a blocked row past ROW_TIMEOUT_S
    except Exception as e:
        raise RowError(f"load failed: {e}") from e

    if is_blocked_page(body_text):
        raise BlockedError("blocked/throttled by the site")

    if not keyword_in_text(keyword, body_text):
        if not looks_like_ranked_list(body_text):
            # Not a normal bestseller list (changed layout, redirect, error
            # page): an error, so it is retried (and alerts if it repeats), not a
            # quiet "not found".
            await _print_page_diagnostic(page, keyword, body_text)
            raise RowError("page does not look like a bestseller list")
        print("  keyword not found", flush=True)
        return False

    rank = await extract_rank(page, keyword)
    print(f"  rank: {rank if rank is not None else 'not found'}", flush=True)

    try:
        # Zoom out before locating the keyword so the element position is
        # computed against the shrunk layout, giving more context around it.
        await asyncio.wait_for(
            page.evaluate("(z) => { document.documentElement.style.zoom = z; }", ZOOM_OUT_FACTOR),
            EVAL_TIMEOUT_S,
        )
        await page.wait_for_timeout(300)
    except Exception as e:
        print(f"  zoom failed: {public_text(e)}", flush=True)

    try:
        await page.get_by_text(keyword_pattern(keyword)).first.scroll_into_view_if_needed(
            timeout=4000
        )
        await page.wait_for_timeout(400)
    except Exception:
        pass

    try:
        raw_png = await page.screenshot(full_page=False)
    except Exception as e:
        raise RowError(f"screenshot failed: {e}") from e
    if is_blank_screenshot(raw_png):  # before the banners, which add contrast
        raise RowError("screenshot looks blank")
    captured_at = datetime.now(timezone.utc)
    try:
        png = add_meta_banner(add_url_banner(raw_png, page.url), row["category"], captured_at)
    except Exception as e:
        print(f"  banner failed ({public_text(e)}); uploading without it", flush=True)
        png = raw_png
    ts = captured_at.strftime("%Y%m%d-%H%M%S")
    name = f"{ts}_{row_suffix(row)}"
    try:
        upload_to_drive(drive_service, drive_folder_id, name, png)
    except Exception as e:
        raise RowError(f"upload failed: {e}") from e
    print("  uploaded screenshot", flush=True)

    if filtered_folder_id:
        if rank is None:
            print("  rank not found; skipping filtered folder update", flush=True)
        else:
            try:
                status = update_filtered_best(
                    drive_service, filtered_folder_id, url, row, rank, ts, png
                )
                print(f"  {status}", flush=True)
            except Exception as e:
                print(f"  filtered rank update failed: {public_text(e)}", flush=True)

    return True


async def process_row_limited(page, *args):
    """process_row with a whole-row time limit, so one hung page cannot
    stall the rest of the chunk."""
    try:
        return await asyncio.wait_for(process_row(page, *args), ROW_TIMEOUT_S)
    except asyncio.TimeoutError as e:
        raise RowError(f"row timed out after {ROW_TIMEOUT_S} s") from e


def summarize(label, start, end, found, not_found, errors, skipped=0, not_found_rows=()):
    total = end - start
    text = (
        f"sheet {label} rows {start + 1}-{end}: {found} screenshots, "
        f"{not_found} keyword not found, {skipped} already done this hour, "
        f"{len(errors)} errors (of {total})"
    )
    if not_found_rows:
        text += "; not found: " + ", ".join(f"row {n}" for n in list(not_found_rows)[:20])
    return text


def context_kwargs(locale):
    """Browser-context options for a locale (None = viewport only)."""
    kwargs = {"viewport": VIEWPORT}
    if locale:
        # Only mapped English hosts change; other hosts stay exactly as before.
        kwargs["locale"] = locale
        kwargs["extra_http_headers"] = dict(ACCEPT_LANGUAGE)
    return kwargs


async def cmd_run(matrix_entry):
    # Stamps this run's result file and is "now" for the error streak, so a
    # slow run and a quick retry after it keep their real distance.
    run_start = int(time.time())
    sheet_id, drive_folder_id, filtered_folder_id, start, end, markers_id, hkey = decode_matrix_entry(matrix_entry)
    creds = get_credentials()
    sheets_service = build("sheets", "v4", credentials=creds, cache_discovery=False)
    drive_service = build("drive", "v3", credentials=creds, cache_discovery=False)

    label = sheet_id[:8]  # public logs: id prefix only
    try:
        title = get_sheet_title(sheets_service, sheet_id)
    except Exception:
        title = label
    rows = load_rows(sheets_service, sheet_id)[start:end]
    last = start + len(rows)  # the sheet may have shrunk since dispatch
    print(f"=== Sheet '{label}' rows {start + 1}-{last} ===", flush=True)
    if not rows:
        print(f"::warning::chunk rows {start + 1}-{end} is empty (sheet shrank since dispatch)", flush=True)

    force = os.environ.get("FORCE_RERUN", "").strip().lower() == "true"
    try:
        done = set() if force else taken_since(drive_service, drive_folder_id, hour_key_start(hkey))
    except Exception as e:
        done = set()
        print(f"::warning::could not list this hour's screenshots (no row skipping): {public_text(e)}", flush=True)

    found = 0
    not_found = 0
    skipped = 0
    deferred = 0
    errors = []
    not_found_rows = []
    found_rows = []
    skipped_rows = []
    error_rows = []
    blocked_final = []
    blocked_rows = []  # (row number, row, locale) still blocked after the in-row retry
    recovered = 0
    started = time.monotonic()
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        # One context per locale, created on first use and kept for the chunk.
        contexts = {}  # locale (None = default) -> [context, page]

        async def page_for(locale):
            if locale not in contexts:
                context = await browser.new_context(**context_kwargs(locale))
                try:
                    page = await context.new_page()
                except BaseException:
                    try:
                        await asyncio.wait_for(context.close(), PAGE_CLOSE_TIMEOUT_S)
                    except Exception:
                        pass
                    raise
                contexts[locale] = [context, page]
            return contexts[locale][1]

        try:
            for i, row in enumerate(rows, start=start + 1):
                if time.monotonic() - started > RUN_BUDGET_S:
                    deferred = last - i + 1
                    print(f"::warning::time budget used; {deferred} rows left for the next run", flush=True)
                    break
                if row_suffix(row) in done:
                    # Already captured this hour (an earlier run that was cut off,
                    # or a duplicate row in the sheet).
                    skipped += 1
                    skipped_rows.append(i)
                    continue
                locale = _row_locale(row["url"])
                try:
                    page = await page_for(locale)
                    if await process_row_limited(page, row, drive_service, drive_folder_id, filtered_folder_id, label):
                        found += 1
                        found_rows.append(i)
                        done.add(row_suffix(row))
                    else:
                        not_found += 1
                        not_found_rows.append(i)
                except Exception as e:
                    if isinstance(e, BlockedError):
                        # Reported only after the fresh-context retries below.
                        blocked_rows.append((i, row, locale))
                    else:
                        errors.append(f"row {i}: {e}")
                        error_rows.append(i)
                    print(f"  ERROR row {i}: {public_text(e)}", flush=True)
                    # A fresh page after any failure, so one stuck or crashed
                    # page can't take down the rest of the chunk.
                    if locale in contexts:
                        old_page = contexts[locale][1]
                        try:
                            await asyncio.wait_for(old_page.close(), PAGE_CLOSE_TIMEOUT_S)
                        except Exception:
                            pass
                        contexts[locale][1] = await contexts[locale][0].new_page()

            for i, row, locale in blocked_rows:
                last_error = BlockedError("blocked/throttled by the site")
                result = None  # None = not recovered, else True/False like process_row
                for _attempt in range(BLOCKED_RETRY_ATTEMPTS):
                    if time.monotonic() - started > RUN_BUDGET_S:
                        break
                    print(f"  row {i} blocked; retrying in a fresh context in {BLOCKED_RETRY_WAIT_S} s", flush=True)
                    await asyncio.sleep(BLOCKED_RETRY_WAIT_S)
                    fresh = None
                    setup_done = False
                    try:
                        fresh = await browser.new_context(**context_kwargs(locale))
                        fresh_page = await fresh.new_page()
                        setup_done = True
                        result = await process_row_limited(
                            fresh_page, row, drive_service, drive_folder_id, filtered_folder_id, label)
                        break
                    except Exception as e:
                        last_error = e
                        print(f"  ERROR row {i} (fresh context): {public_text(e)}", flush=True)
                        # Only blocked rows are retried: a load or upload error
                        # ends the retries (a landed upload must not be redone).
                        # A context that could not be set up may try again.
                        if setup_done and not isinstance(e, BlockedError):
                            break
                    finally:
                        if fresh is not None:
                            try:
                                await asyncio.wait_for(fresh.close(), PAGE_CLOSE_TIMEOUT_S)
                            except Exception:
                                pass
                if result is None:
                    errors.append(f"row {i}: {last_error}")
                    (blocked_final if isinstance(last_error, BlockedError) else error_rows).append(i)
                elif result:
                    found += 1
                    found_rows.append(i)
                    recovered += 1
                    done.add(row_suffix(row))
                else:
                    not_found += 1
                    recovered += 1
                    not_found_rows.append(i)
            not_found_rows.sort()
        finally:
            for context, _page in contexts.values():
                try:
                    await asyncio.wait_for(context.close(), PAGE_CLOSE_TIMEOUT_S)
                except Exception:
                    pass
            await browser.close()

    summary = summarize(label, start, last, found, not_found, errors, skipped, not_found_rows)
    if recovered:
        summary += f", recovered {recovered} blocked row(s) in a fresh context"
    print(f"Done: {summary}", flush=True)
    # Rows are keyed by URL across runs, so a reordered sheet keeps each
    # row's error streak. Deferred rows have no result and no key.
    row_keys = {i: url_key(row["url"]) for i, row in enumerate(rows, start=start + 1)}
    failed_rows = sorted(error_rows + blocked_final)
    error_keys = {row_keys[i] for i in failed_rows}
    ok_keys = {row_keys[i] for i in found_rows + not_found_rows + skipped_rows} - error_keys
    alert_keys = set()
    if error_keys:
        # Read before this run's result is written: history is earlier runs only.
        try:
            history, alerts = read_history(drive_service, markers_id, sheet_id,
                                           datetime.now(timezone.utc) - STREAK_LOOKBACK)
            alert_keys = streak_alert_keys(error_keys, history, alerts, now=run_start)
        except Exception as e:
            print(f"::warning::could not read earlier results (no error-streak alert): {public_text(e)}", flush=True)
    result_written = False
    try:
        write_result(drive_service, markers_id, sheet_id, hkey, start, end, {
            "found": found_rows, "not_found": not_found_rows, "blocked": blocked_final,
            "error": error_rows, "skipped": skipped_rows},
            {"error": error_keys, "ok": ok_keys}, unix_time=run_start)
        result_written = True
    except Exception as e:
        print(f"::warning::could not write result file: {public_text(e)}", flush=True)
    if deferred:
        summary += f", {deferred} left for the next run"
        notify_slack(f":warning: Screenshots for {title}: {summary} (the time budget ran out; "
                     f"the next run this hour continues if the hour is in run_hours).")
    for err in errors[:20]:
        print(f"  - {public_text(err)}", flush=True)
    # "Keyword not found" is normal (books climb the charts over days): never
    # an alert. A row error alerts once, when the same URL also errored in its
    # previous result (two in a row); one message lists every such row. Row
    # errors never make the run red: red runs (and the workflow alert) are
    # kept for crashes, timeouts and dispatch problems.
    if alert_keys:
        alert_rows = [i for i in failed_rows if row_keys[i] in alert_keys]
        first = next((e for e in errors if e.startswith(f"row {alert_rows[0]}:")), errors[0] if errors else "")
        word = "row" if len(alert_rows) == 1 else "rows"
        row_locale = {i: _row_locale(row["url"]) for i, row in enumerate(rows, start=start + 1)}
        # blocked_final, not alert_rows, is the count of expected-market rows
        # actually down this run: two rows can reach the two-in-a-row streak
        # in different runs (one already quiet, one just arriving) and still
        # be simultaneously blocked - alert_rows alone would miss that.
        expected_blocked_this_run = [i for i in blocked_final if row_locale.get(i) in EXPECTED_BLOCK_LOCALES]
        quiet_row = (len(alert_rows) == 1 and alert_rows[0] in blocked_final
                    and row_locale.get(alert_rows[0]) in EXPECTED_BLOCK_LOCALES
                    and len(expected_blocked_this_run) == 1)
        if quiet_row:
            # No Slack ping: no action would follow. The daily digest still
            # reports it; nothing here skips writing this run's own result.
            print(f"  streak alert for row {alert_rows[0]} suppressed: known accepted residual "
                  f"blocking for this market", flush=True)
        elif notify_slack(f":warning: Screenshots for {title}: {word} {_row_list(alert_rows)} failed twice in a row "
                        f"(first error: {first[:200]}). Later runs keep retrying; the daily digest lists rows "
                        f"still failing."):
            # A separate marker (not the result file) records the alert, so a
            # result file that fails to write cannot make later runs alert again.
            try:
                write_marker(drive_service, markers_id, alert_marker_name(sheet_id, int(time.time())),
                             "URL keys of a sent streak alert are in this file's description",
                             json.dumps({"keys": sorted(alert_keys)}))
            except Exception as e:
                print(f"::warning::could not record the streak alert (it may repeat): {public_text(e)}",
                      flush=True)
        elif slack_configured():
            # Red run: the workflow's alert job then reports it instead.
            raise RuntimeError("row-error alert could not be posted to Slack")
        else:
            print("::warning::row-error alert not sent: SLACK_WEBHOOK_URL is not set", flush=True)
    if failed_rows and not result_written:
        # Without this run's result, later runs cannot see the error streak,
        # so a Drive outage would stay green and silent. Red run: the
        # workflow's alert job reports it.
        raise RuntimeError(f"{len(failed_rows)} row error(s) and the result file could not be written "
                           f"(no error-streak tracking)")
    if errors or deferred:
        # No marker and exit 0: the next trigger this hour (the :25 retry)
        # reruns this chunk and skips the rows that already have a screenshot.
        print("::warning::" + summary, flush=True)
        return
    try:
        mark_chunk_done(drive_service, markers_id, sheet_id, hkey, start, end, summary)
    except Exception as e:
        print(f"::warning::could not write done-marker: {public_text(e)}", flush=True)
        notify_slack(f":warning: Screenshot chunk done but its marker failed ({title}): {e}")


# ---------- entry ----------

def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("dispatch", help="Read control sheet, output matrix")
    p_run = sub.add_parser("run", help="Process one chunk of a data sheet")
    p_run.add_argument("--job", default=os.environ.get("MATRIX_JOB", ""),
                       help="matrix entry from dispatch (default: $MATRIX_JOB)")

    args = parser.parse_args()
    if args.cmd == "run" and not args.job:
        parser.error("run needs --job or MATRIX_JOB")
    try:
        if args.cmd == "dispatch":
            cmd_dispatch()
        else:
            asyncio.run(cmd_run(args.job))
    except SystemExit:
        raise
    except Exception as e:
        # No raw traceback in the public log: error class and filtered text.
        print(f"::error::{type(e).__name__}: {public_text(e)}", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
