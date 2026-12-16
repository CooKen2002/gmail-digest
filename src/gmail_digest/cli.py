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
    for stream in (sys.stdout, sys.stderr):  # Windows consoles/pipes are often cp1252: never crash on a subject
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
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
    b = sub.add_parser("backfill", help="classify the last N days into the database (read-only, resumable)")
    b.add_argument("--days", type=int, default=30)
    b.add_argument("--limit", type=int, help="stop after classifying this many emails (for a trial)")
    b.add_argument("--no-sheet", action="store_true", help="do not sync the Google Sheet afterwards")
    ev = sub.add_parser("eval", help="golden-set accuracy tools")
    evs = ev.add_subparsers(dest="eval_cmd", required=True)
    ee = evs.add_parser("export", help="write a sample to the Sheet's 'Golden' tab for you to correct")
    ee.add_argument("--n", type=int, default=100)
    ee.add_argument("--seed", type=int, default=1)
    evs.add_parser("import", help="read your corrections from the 'Golden' tab")
    er = evs.add_parser("run", help="score the current prompt/model/rules against the golden set")
    er.add_argument("--refresh", action="store_true", help="ignore the raw-answer cache and re-ask Gemini")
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
    if a.cmd == "backfill":
        return cmd_backfill(a, s)
    if a.cmd == "eval":
        return cmd_eval(a, s)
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


def cmd_backfill(a, s) -> int:
    from .classifier import Classifier
    from .gmail_client import GmailClient, ReauthRequired
    from .pipeline import backfill
    from .state import State
    try:
        gmail = GmailClient()
    except ReauthRequired as ex:
        print(f"ERROR: {ex}", file=sys.stderr)
        return 2

    def progress(res, total):
        if res.classified % 10 == 0:
            print(f"  {res.classified} classified ({res.already_stored} already stored, {total} in window)", flush=True)
    res = backfill(s, gmail, Classifier(s), State(), days=a.days, limit=a.limit, sync_sheet=not a.no_sheet, progress=progress)
    print(f"backfill {a.days}d: {res.classified} classified, {res.already_stored} already stored, "
          f"{res.excluded} excluded, {len(res.failures)} failed; {res.total} mails in window"
          + ("; Sheet synced" if res.synced else ""))
    for f in res.failures[:5]:
        print(f"  FAILED {f.subject[:50]!r}: {f.error[:100]}")
    if res.failures:
        print("  re-run the same command to retry the failed ones (stored mail is skipped)")
    return 1 if res.failures else 0


def cmd_eval(a, s) -> int:
    from . import evaluation as ev
    from .classifier import Classifier
    from .exporters import SheetsSync, build_sheets_service
    from .gmail_client import GmailClient, ReauthRequired, get_credentials
    from .state import State
    try:
        if a.eval_cmd == "run":
            clf = Classifier(s)
            cache = ev.RawCache(ev.prompt_key(s, clf))
            if a.refresh:
                cache.clear()
            res, _, pr = ev.run_eval(s, clf, GmailClient, cache=cache,
                                     progress=lambda n, t: print(f"  {n}/{t} classified", flush=True) if n % 10 == 0 else None)
            print(f"{res.n} scored ({pr.cached} cached, {pr.classified} new, {len(pr.failures)} failed)")
            print(f"category {res.category_acc:.1%} · urgency {res.urgency_acc:.1%} · tags exact {res.tags_exact_acc:.1%} · "
                  f"unsafe archives {len(res.unsafe_archive)} · urgent missed {len(res.missed_urgent)}")
            bad = res.verdict(s)
            print("PASS" if not bad else "FAIL: " + "; ".join(bad))
            print(f"report: {ev.report_path()}")
            return 1 if bad else 0

        if not s.sheet_id:
            raise ev.EvalError("set sheet_id in config/config.toml first (the golden set is edited in your Sheet)")
        sync = SheetsSync(build_sheets_service(get_credentials()), s.sheet_id)
        st = State()
        if a.eval_cmd == "export":
            rows = st.messages_since(0)
            if not rows:
                raise ev.EvalError("no stored mail yet: run `gmail-digest backfill --days 30` first")
            taken = set(ev.load_golden()) | sync.keys(ev.GOLDEN_TAB)
            sample = ev.sample_rows(rows, a.n, a.seed, exclude=taken)
            out = ev.export_golden(sync, sample, s)
            print(f"{len(rows)} stored mails; exported {out['added']} new rows to the '{ev.GOLDEN_TAB}' tab "
                  f"({len(taken)} already there or imported)")
            print("Next: open the tab, fix every wrong correct_category / correct_urgency / correct_tags "
                  "(dropdowns for the first two; tags comma-separated), scan ALL rows, then run `gmail-digest eval import`.")
            if len(sample) < a.n:
                print(f"note: only {len(sample)} un-sampled mails were available; run `backfill` for more history")
            return 0
        golden, changed = ev.parse_golden_sheet(sync.read_all(ev.GOLDEN_TAB, "L"), s, st)
        merged = {**ev.load_golden(), **golden}
        ev.save_golden(merged)
        print(f"imported {len(golden)} rows ({changed} corrected by you); golden set now has {len(merged)} emails")
        if golden and not changed:
            print("WARNING: you changed nothing. If you did not review every row, the score will flatter the pipeline.")
        return 0
    except ReauthRequired as ex:
        print(f"ERROR: {ex}", file=sys.stderr)
        return 2
    except ev.EvalError as ex:
        print(f"ERROR: {ex}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
