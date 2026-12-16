from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime

from dotenv import load_dotenv

from .config import PROJECT_ROOT, data_dir, load_settings


def parse_when(s: str | None) -> int | None:
    if not s:
        return None
    return int(s) if s.isdigit() else int(datetime.fromisoformat(s).timestamp())


def main(argv=None) -> int:
    load_dotenv(PROJECT_ROOT / ".env")
    logging.basicConfig(filename=data_dir() / "run.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser("gmail-digest")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="fetch, classify, export (read-only unless --apply)")
    r.add_argument("--after", help="ISO date/time or epoch seconds (overrides watermark)")
    r.add_argument("--before")
    r.add_argument("--apply", action="store_true", help="apply mailbox policy after a fully successful run")
    r.add_argument("--dry-run", action="store_true", help="local files only; no Sheets, state or mutations")
    r.add_argument("--include-processed", action="store_true", help="with --dry-run: re-classify already processed mail")
    u = sub.add_parser("undo", help="restore the labels a run changed (preview unless --yes)")
    u.add_argument("run_id")
    u.add_argument("--yes", action="store_true", help="actually restore (default: preview only)")
    sub.add_parser("auth", help="run OAuth consent flow")
    sub.add_parser("status", help="show recent runs")
    sub.add_parser("mcp", help="start MCP server (stdio)")
    a = ap.parse_args(argv)

    if a.cmd == "auth":
        from .gmail_client import get_credentials
        get_credentials(interactive=True)
        print("Authorized.")
        return 0
    if a.cmd == "status":
        from .state import State
        for row in State().last_runs():
            print(row)
        return 0
    if a.cmd == "mcp":
        from .mcp_server import mcp
        mcp.run()
        return 0

    from .classifier import Classifier
    from .gmail_client import GmailClient, ReauthRequired
    from .pipeline import run
    from .state import State
    s = load_settings()
    if a.cmd == "undo":
        from .actions import undo_run
        try:
            out = undo_run(a.run_id, GmailClient(), State(), execute=a.yes)
        except ReauthRequired as ex:
            print(f"ERROR: {ex}", file=sys.stderr)
            return 2
        verb = "restored" if a.yes else "would restore"
        print(f"run {a.run_id}: {out['recorded']} changes recorded, {verb} {out['restored'] if a.yes else out['to_restore']}"
              + ("" if a.yes else "  (re-run with --yes to apply)"))
        return 0
    from .telegram import from_env
    state = State()
    notifier = None if a.dry_run else from_env(s, state)   # a dry run never sends anything
    if s.telegram_enabled and notifier is None and not a.dry_run:
        print("WARNING: telegram is enabled but TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are missing in .env", file=sys.stderr)
    try:
        gmail = GmailClient()
    except ReauthRequired as ex:
        logging.error("REAUTH NEEDED: %s", ex)
        print(f"ERROR: {ex}", file=sys.stderr)
        if notifier:
            notifier.alert(str(ex))
        return 2
    try:
        res = run(s, gmail, Classifier(s), state, after=parse_when(a.after), before=parse_when(a.before),
                  apply=a.apply, dry_run=a.dry_run, include_processed=a.include_processed, notifier=notifier)
    except Exception as ex:
        logging.exception("run failed")
        print(f"ERROR: run failed: {type(ex).__name__}: {ex}", file=sys.stderr)
        if notifier:
            notifier.alert(f"run failed: {type(ex).__name__}: {str(ex)[:200]}")
        return 3
    print(f"{len(res.records)} processed, {len(res.failures)} failed, {res.applied} mutated -> {res.md_path}")
    if res.plan.get("items"):
        from .actions import describe_plan
        print("Mailbox plan" + (" (applied)" if res.applied else " (NOT applied)") + f"  run_id={res.run_id}")
        print("\n".join(describe_plan(res.plan)))
    if a.dry_run and res.telegram_text:
        import re
        print("Telegram preview (not sent):\n" + re.sub(r"<[^>]+>", "", res.telegram_text))
    logging.info("run %s ok=%d failed=%d applied=%d", res.run_id, len(res.records), len(res.failures), res.applied)
    return 1 if res.failures else 0


if __name__ == "__main__":
    sys.exit(main())
