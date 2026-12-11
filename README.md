# Screenshotting

Takes bestseller-rank proof screenshots of Amazon category pages and saves them to Google Drive. Runs on GitHub Actions.

## How it works
1. `dispatch` (every hour) reads the control sheet. A job runs when the current local time is inside its window and the hour is in `run_hours`.
2. Each due data sheet is split into chunks of `chunk_rows` rows; each chunk runs as its own job, up to 6 at a time.
3. Each row's page is opened; if the keyword (book title) is on it, the visible area is saved to the sheet's Drive folder, with the URL, category and time stamped on top.
4. The best (lowest) rank seen per URL is kept in the `<sheet title> filtered` folder.
5. No repeats within an hour: before each row, the job skips it if the sheet's folder already has that row's screenshot from this local hour (this also skips duplicate rows in a sheet). A chunk where every row worked leaves a marker in `_screenshot_run_markers` (inside the Drive folder), so later runs that hour skip it; a chunk with errors is retried by the next trigger, for the failed rows only. Run the workflow by hand with `force` ticked to redo an hour anyway.
6. Slack alerts (when `SLACK_WEBHOOK_URL` is set) only when proof is at risk, one message per problem:
   - "Keyword not found" is normal (books take time to climb the charts): no alert, the run stays green; the daily digest reports it per row.
   - A row that errors or is blocked does not by itself turn the run red (the chunk gets no marker, so the next trigger retries it). It posts one warning when the same URL also errored in its previous result (two in a row); runs that start less than 10 minutes apart count as one. It stays quiet while the streak lasts (a small `alerted_` marker remembers the alert even if a result file failed to save) and resets once the row works. The run turns red, so the workflow alert reports it instead, when that warning cannot be posted although `SLACK_WEBHOOK_URL` is set (without it the run only logs a warning), or when a run has row errors and its result file cannot be saved (later runs could not see the streak). A blank screenshot and a page that is not a bestseller list count as row errors; the latter logs only the store host, an allow-listed first path part, the text length, the rank-badge count and matched hint words (no page text, titles or links). A keyword matches only within one line of the page text, unless the keyword cell itself contains a line break. Block-page text is matched after Unicode NFC normalization, with hyphen variants read as "-".
   - Once per book window: a warning when it is still not found on any chart 48 h after its start. A sheet reused for a later promo (new start date) is checked again; a book with any screenshot is not checked again.
   - Once per book window, on its first dispatch: a warning if the row was added after at least `LATE_ENTRY_MISSED_RUNS` (2) of its own scheduled run-hours have already passed, naming the hours of proof already lost - one missed run-hour alone is routine (the row was added mid-hour, or a trigger was late) and stays quiet.
   - Red runs (crashes, timeouts, dispatch problems) post a run-failed alert from the workflow.
   - Daily digest after 09:00 IST: screenshots per book in the last 24 h and per-row results; a book with no screenshot at all since its start is flagged once it is 48 h past its start (a book that ranked and then dropped off is not flagged).

## Control sheet
- Tab `Jobs`: A sheet URL, B start `YYYY-MM-DD HH:MM`, C stop `YYYY-MM-DD HH:MM`, D timezone (e.g. `Asia/Kolkata`; empty = UTC).
- Tab `Settings` (optional): `run_hours` = comma list of local hours 0-23 (24 = midnight), default `9,19`; `chunk_rows`, default `120`, max `200`.
- Data sheet: header row, then A category, B URL, C country, D keyword.
- Share the control sheet and every data sheet (view) and the Drive folder (edit) with the service account.

## Secrets (repo Settings > Secrets and variables > Actions)
- `GOOGLE_CREDENTIALS_JSON`: service account key, saved on ONE line (a multi-line value makes GitHub drop the job list as "may contain secret").
- `CONTROL_SHEET_ID`, `DRIVE_FOLDER_ID`.
- `SLACK_WEBHOOK_URL` (optional): the alerts and daily digest in step 6 above.

## Triggers
- GitHub schedule at minute 35 every hour (GitHub may delay or skip these).
- Weekly keepalive (Monday 03:50 UTC): re-enables the workflow against GitHub's 60-day inactivity switch-off for public repos. It rides on GitHub's own schedule, which can skip runs, so have the external caller also send `PUT /repos/<owner>/<repo>/actions/workflows/screenshot.yml/enable` weekly.
- Optional external hourly trigger: `POST /repos/<owner>/<repo>/actions/workflows/screenshot.yml/dispatches` with `{"ref":"main"}`.

## Local test
```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```
