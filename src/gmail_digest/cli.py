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
    try:
        gmail = GmailClient()
    except ReauthRequired as ex:
        logging.error("REAUTH NEEDED: %s", ex)
        print(f"ERROR: {ex}", file=sys.stderr)
        return 2
    res = run(s, gmail, Classifier(s), State(), after=parse_when(a.after), before=parse_when(a.before),
              apply=a.apply, dry_run=a.dry_run, include_processed=a.include_processed)
    print(f"{len(res.records)} processed, {len(res.failures)} failed, {res.applied} mutated -> {res.md_path}")
    logging.info("run %s ok=%d failed=%d applied=%d", res.run_id, len(res.records), len(res.failures), res.applied)
    return 1 if res.failures else 0


if __name__ == "__main__":
    sys.exit(main())
