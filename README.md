# gmail-digest

Gmail -> clean -> Gemini classify/extract -> Markdown/xlsx/Google Sheets -> policy-based labels. Also an MCP server.

## Setup
1. `python -m venv .venv && .venv\Scripts\pip install -e ".[dev]"` (Python >=3.10; 3.12 recommended)
2. Google Cloud: enable Gmail API + Sheets API, create an OAuth **Desktop** client, save as `%APPDATA%\gmail-digest\credentials.json`.
   No custom domain? Keep the consent screen in **Testing** (add yourself as a test user). Tokens then expire every ~7 days:
   when a run prints `Google login expired`, just run `gmail-digest auth` again (exit code 2 in the log).
3. `copy .env.example .env` and set `GEMINI_API_KEY`. Check `model` in `config/config.toml` against current Gemini docs.
4. Optional: create a Google Sheet, put its id in `sheet_id` in `config/config.toml`.
5. `gmail-digest auth`

## Use
- `gmail-digest run --dry-run` — local files only, nothing persisted or changed (start here)
- `gmail-digest run` — Sheets + state, no mailbox changes
- `gmail-digest run --apply` — also apply the category policy (only if zero failures)
- `gmail-digest run --dry-run --apply` — preview the mailbox plan (which labels are reused or created, how many archived/starred/marked read); writes nothing
- `gmail-digest undo <run_id>` — preview what a run changed and can be restored; add `--yes` to restore. Only what the run changed is reverted; your own later label edits are left alone. `<run_id>` is printed after each `--apply` run and listed by `status`
- `gmail-digest status` | `gmail-digest mcp`

### Mailbox rules (config/config.toml)
- Category label: an existing label is reused (case/accent-insensitive, or via `aliases`), otherwise `AI/<label>` is created. Built-in Gmail labels are never used or touched.
- `[actions.noise|normal|urgent]` add/remove system labels. Safety rules in code: urgent mail keeps INBOX and UNREAD; INBOX is never removed for `never_archive` categories, starred mail or `allowlist_senders`; TRASH/SPAM can never be modified.
- `min_urgency` per category sets a floor (Jobs never counts as noise, so job alerts are not archived).

## Digest, Sheet and Telegram
- **Digest** (`digests/*.md`, `.xlsx`): one row per Gmail thread, most urgent first: Needs attention > Worth reading (by category) > Noise (one line each). Fields come from `[categories.*.fields]` in config.
- **Sheet**: one tab per category (columns come from config) plus a mobile-first **Today** tab (urgent threads and highlighted categories, most urgent/soonest due first, clickable "open" link). Rows are upserted by message id, so re-runs never duplicate. If a tab's columns change, the old tab is renamed `<tab> (old)` and the new one is rebuilt from stored mail; nothing is overwritten.
- **Telegram** (optional, send-only): at most `max_items` top items with sender, one-line summary and link, then counts and the Sheet link. Codes and long numbers are masked. Also delivers "run failed" and "Google login expired" alerts. To enable: create a bot with @BotFather, put `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env`, set `[telegram] enabled = true`. Failures retry on the next run (dropped after 5 attempts or 48 h) and never block mailbox changes. `--dry-run` prints a preview instead of sending.
- Order of a normal run: classify all -> SQLite -> Sheet -> mailbox changes (`--apply`, only if nothing failed) -> mark processed -> Telegram.

## Backfill and accuracy evaluation

```
gmail-digest backfill --days 30 --limit 10   # try a few first; read-only, resumable, Ctrl+C is safe
gmail-digest backfill --days 30              # fills SQLite + the Sheet; never touches Gmail labels
gmail-digest eval export --n 100             # adds a stratified sample to a "Golden" tab (append-only)
# in the Sheet: fix correct_category / correct_urgency / correct_tags (dropdowns) on every row
gmail-digest eval import                     # validates (errors list sheet row numbers) and saves golden.json
gmail-digest eval run                        # scores the pipeline, writes eval_report.md, exit 1 if below [eval] thresholds
```

Gemini answers are cached per (model + prompt + schema), so changing `[[rules]]`, actions or thresholds re-scores instantly
with no Gemini calls; changing the prompt or categories re-asks Gemini. Unsafe archives (mail the pipeline would archive
that you marked as needing to stay) and missed urgent mail are reported separately. Golden data and the cache live in
`%APPDATA%\gmail-digest` (not the repo).

## Scheduling (Windows Task Scheduler)
- Register: `powershell -ExecutionPolicy Bypass -File scripts\register_task.ps1` (task `GmailDigestDaily`, daily at `schedule_time` from config (default 08:00; re-run this after changing it), catches up after a missed start, runs only while you are logged in, does not wake the PC). Remove with `scripts\unregister_task.ps1`.
- Apply mode: `run_daily.bat` has `set "FLAGS="` (digest only). Change it to `set "FLAGS=--apply"` to let the daily run label/star/mark-read per `config/config.toml`.
- Logs: `logs\task.log`; `gmail-digest status` lists recent runs. Exit code 2 = Google login expired (popup appears) -> run `gmail-digest auth` (about weekly in Testing mode); 1 = some emails failed (no mailbox changes that run).

## MCP client config
`{"mcpServers":{"gmail-digest":{"command":"E:\workspace\Cuong\learn-claude\.venv\Scripts\gmail-digest.exe","args":["mcp"]}}}`
Read tools query the local SQLite store only (no Gmail/Gemini call, no email bodies): `search_messages` (text, category, urgency, tag, days), `generate_digest`, `get_thread`, `recent_runs`. Run `gmail-digest run` or `backfill` first so there is data to query.
Write path: `preview_actions` -> `apply_actions(plan_id)` (plan uses each message's current Gmail labels; cap 50, 60 min expiry, single use, audited; revert with `gmail-digest undo`).

## Tests
`pytest` (fakes only, no network).
