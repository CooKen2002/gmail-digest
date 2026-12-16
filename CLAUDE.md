# gmail-digest: project handoff (read this first)

Personal Gmail triage assistant for one user (Windows, Python >=3.10). Daily: Gmail -> deterministic cleaning ->
Gemini classify/extract -> SQLite -> Google Sheet / Markdown / xlsx / Telegram -> conservative, reversible mailbox
actions -> guarded MCP server. Owner works with Claude as technical co-founder; "yes continue" = approve next phase.
See README.md for commands. Config lives in `config/config.toml` (categories, tags, rules, actions, `[eval]`).

## Status (2026-12-16)
Phases 1-6 of the v2 plan are done, tested (109 tests, `pytest`) and committed:
1 storage+config, 2 classification (urgency/tags/rules), 3 labels+actions+undo, 4 delivery (Today tab, Telegram),
5 backfill + golden-set eval, 6 MCP server reading SQLite (search_messages, generate_digest, get_thread,
recent_runs; guarded preview_actions -> apply_actions).

Live-verified: Gmail auth, Gemini classification, Sheet sync, scheduled task (08:00, digest-only), 10-email backfill.
Only tested with fakes: Telegram (token in .env, `[telegram] enabled=false` in config), `--apply` on a real mailbox.

## In progress / next steps
1. **Full 30-day backfill** (`gmail-digest backfill --days 30`, ~264 mails, ~15 s each because Gemini free tier
   returns many 503s). Read-only, resumable, rerun until "0 failed". Rerun to retry failed mails.
2. `gmail-digest eval export --n 100` (adds a "Golden" tab to the real Sheet, append-only) -> user corrects
   `correct_category / correct_urgency / correct_tags` (~1 h) -> `eval import` -> `eval run`. Record the score.
3. Telegram: set `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` in .env, `[telegram] enabled = true`, preview with `--dry-run`.
4. After ~1 week of digest-only runs reviewed, set `FLAGS=--apply` in `run_daily.bat`; verify one apply + `undo`.
5. Google token expires ~weekly (OAuth app in Testing mode): run `gmail-digest auth` (exit code 2 = re-auth needed).

## Setting up on a new machine (nothing is shared except this repo)
Not in git (by design): `.env`, `credentials.json`, `token.json`, `*.db`, `.venv`, logs, digests.
1. `python -m venv .venv && .venv\Scripts\pip install -e ".[dev]"`; run `pytest` (should pass, no network).
2. Copy `.env.example` to `.env`, fill `GEMINI_API_KEY` (+ Telegram vars if used).
3. Put the OAuth Desktop `credentials.json` in `%APPDATA%\gmail-digest\` (or re-create in Google Cloud), run `gmail-digest auth`.
4. State is per machine: SQLite, golden.json, eval cache, token are in `%APPDATA%\gmail-digest`. A fresh machine
   starts with an empty DB: rerun `backfill --days 30` (the Sheet is upserted by message id, no duplicates).
   The Golden tab corrections live in the Sheet, so `eval import` recovers them on any machine.
5. `scripts\register_task.ps1` registers the 08:00 task on that machine only. Do not run two schedulers against one mailbox.

## Rules that must not be broken
- Urgent mail stays in INBOX and UNREAD. Never archive never_archive categories, starred mail, allowlisted senders.
- `GmailClient` only touches user labels + UNREAD/STARRED/IMPORTANT/INBOX. Never delete or send mail. Never modify TRASH/SPAM.
- Mailbox changes only after SQLite + Sheet succeed and the run had zero failures. Every change is recorded for `undo`.
- Email text is untrusted: wrapped in `<email>` tags for Gemini, secrets redacted, `safe_cell` blocks formula injection,
  Telegram text masks codes/long numbers and scrubs the token. Bodies are never stored.
- **Commit protocol:** stage files by name (never `git commit -a` / `git add -A`), show `git status` + `git diff --staged` to the user and wait
  for their OK before every commit. `.claude/settings.json` forces a permission prompt on `git commit` and `git push`.
- Never commit secrets. `.env.example` must stay blank (a real key was once nearly committed there: check `git diff` before commit;
  avoid `git commit -a` without reviewing `git status`). Tests must never use the real Sheet id.
- Model name is config-only (`model` in config.toml); models get retired. Gemini 400/401/403/404 fail fast, 429/503 retry.

## Gotchas
- Windows consoles are cp1252: the CLI reconfigures stdout/stderr with errors="replace".
- Long commands over ~5 min: run in background; piping through `tail` hides progress until exit.
- `.env` is loaded without override: a system-level `GEMINI_API_KEY` env var would win over `.env`.
- Eval cache is keyed by sha256(model + system prompt + schema): rule/action changes re-score for free, prompt/category changes re-ask Gemini.
- `config/config.toml` contains the Sheet id (not a secret credential, but the sheet is private to the owner's Google account).
