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
- `gmail-digest status` | `gmail-digest mcp`
- Schedule: Task Scheduler -> `run_daily.bat` at 08:00, enable "Run task as soon as possible after a scheduled start is missed".

## MCP client config
`{"mcpServers":{"gmail-digest":{"command":"E:\workspace\Cuong\learn-claude\.venv\Scripts\gmail-digest.exe","args":["mcp"]}}}`
Tools: fetch_and_classify, generate_digest, preview_actions -> apply_actions(plan_id) (cap 50, 60 min expiry, single use, audited).

## Tests
`pytest` (fakes only, no network).
