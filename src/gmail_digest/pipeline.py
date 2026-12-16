"""Orchestration: fetch -> clean -> classify -> store -> export -> (optional) mutate -> notify.

Order matters and is the safety contract:
  1. classify everything; any failure means NO mailbox changes this run
  2. write rows to SQLite (source of truth), then the Sheet (both required before any mutation)
  3. only then apply mailbox changes, mark mail processed, move the watermark
  4. Telegram last, best-effort: it can fail without affecting anything above."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import actions, digest as dg, exporters
from .classifier import Classifier
from .config import PROJECT_ROOT, Settings
from .gmail_client import GmailClient
from .labels import LabelResolver
from .models import Failure, Record
from .state import State


@dataclass
class RunResult:
    run_id: str = ""
    records: list[Record] = field(default_factory=list)
    failures: list[Failure] = field(default_factory=list)
    plan: dict = field(default_factory=dict)
    applied: int = 0
    apply_stats: dict = field(default_factory=dict)
    md_path: Path | None = None
    window: tuple[int, int] = (0, 0)
    telegram_text: str = ""
    sheet_report: dict = field(default_factory=dict)


def build_query(settings: Settings, after: int, before: int | None) -> str:
    q = f"{settings.base_query} after:{after}"
    return f"{q} before:{before}" if before else q


def sheet_url(settings: Settings) -> str:
    return f"https://docs.google.com/spreadsheets/d/{settings.sheet_id}/edit" if settings.sheet_id else ""


def collect(settings: Settings, gmail: GmailClient, clf: Classifier, state: State,
            after: int, before: int | None, skip_processed: bool = True):
    ids = gmail.list_ids(build_query(settings, after, before))
    records: list[Record] = []
    failures: list[Failure] = []
    skipped: list[str] = []
    for mid in ids:
        if skip_processed and state.is_processed(mid):
            continue
        e = gmail.get_email(mid, settings.max_body_chars)
        if any(s.lower() in e.sender.lower() for s in settings.excluded_senders):
            skipped.append(mid)
            continue
        try:
            records.append(Record(email=e, classified=clf.classify(e).to_row(e, "", settings.model)))
        except Exception as ex:
            failures.append(Failure(message_id=mid, subject=e.subject, internal_ts=e.internal_ts, error=str(ex)[:300]))
    return records, failures, skipped


def _today_rows(settings: Settings, state: State, run_rows: list[dict], now: int) -> list[list]:
    """'Today' tab = top items from the last 24h of stored mail merged with this run's rows."""
    merged = {r["message_id"]: r for r in state.messages_since(now - 86400)}
    merged.update({r["message_id"]: r for r in run_rows})
    return dg.today_rows(dg.build_digest(list(merged.values()), [], settings, "today"))


def run(settings: Settings, gmail: GmailClient, clf: Classifier, state: State, *,
        after: int | None = None, before: int | None = None, apply: bool = False,
        dry_run: bool = False, include_processed: bool = False, out_dir: Path | None = None,
        creds=None, notifier=None, sheets=None) -> RunResult:
    """dry_run: writes only local digest files; no SQLite rows, Sheet, mailbox changes, state or Telegram.
    apply: mutate the mailbox only if every email was classified."""
    started = int(time.time())
    explicit = after is not None
    after = after if explicit else (state.get_watermark() or started - 86400)
    res = RunResult(window=(after, before or started))
    res.run_id = state.start_run()
    try:
        res.records, res.failures, skipped = collect(settings, gmail, clf, state, after, before,
                                                  skip_processed=not (dry_run and include_processed))
        rows = [{**r.classified, "run_id": res.run_id} for r in res.records]
        stamp = datetime.fromtimestamp(started).strftime("%Y-%m-%d_%H%M")
        title = datetime.fromtimestamp(started).strftime("%a %d %b %H:%M")
        d = dg.build_digest(rows, res.failures, settings, title)
        res.plan = actions.build_plan(res.records, settings, LabelResolver(gmail.list_labels(), settings))

        out = out_dir or PROJECT_ROOT / "digests"
        res.md_path = out / f"{stamp}.md"
        res.md_path.parent.mkdir(parents=True, exist_ok=True)
        res.md_path.write_text(dg.render_markdown(d, actions.describe_plan(res.plan)), encoding="utf-8")
        exporters.write_xlsx(rows, settings, out / f"{stamp}.xlsx")
        res.telegram_text = dg.render_telegram(d, sheet_url(settings))   # preview; final text adds apply stats
        if dry_run:
            state.finish_run(res.run_id, "dry-run", len(res.records), len(res.failures))
            return res

        for row in rows:                      # 2. SQLite first, then the Sheet; both before any mutation
            state.upsert_message(row)
        if settings.sheet_id:
            res.sheet_report = exporters.sync_sheets(
                sheets or exporters.build_sheets_service(creds or gmail.creds), settings.sheet_id, settings, rows,
                dg.TODAY_HEADER, _today_rows(settings, state, rows, started),
                load_all=lambda: state.messages_since(0))
        if apply and not res.failures:        # 3. mailbox changes
            res.apply_stats = actions.apply_plan(res.plan, gmail, state, settings, res.run_id, f"run:{res.run_id}")
            res.applied = res.apply_stats["applied"]
        state.mark_processed([r.email.message_id for r in res.records] + skipped, res.run_id)
        if not explicit and before is None:   # only default-window runs move the watermark
            wm = min((f.internal_ts for f in res.failures), default=started + 1) - 1 if res.failures else started
            state.set_watermark(wm)
        state.finish_run(res.run_id, "partial" if res.failures else "ok", len(res.records), len(res.failures),
                         applied=res.applied)
    except Exception as ex:
        state.finish_run(res.run_id, "error", len(res.records), len(res.failures), str(ex)[:300])
        raise

    if notifier:                              # 4. best-effort, after everything is committed
        res.telegram_text = dg.render_telegram(d, sheet_url(settings), res.apply_stats)
        notifier.send(res.run_id, "digest", res.telegram_text)
    return res


# ---------------------------------------------------------------------------------------------- backfill
@dataclass
class BackfillResult:
    run_id: str = ""
    classified: int = 0
    already_stored: int = 0
    excluded: int = 0
    failures: list[Failure] = field(default_factory=list)
    synced: bool = False
    total: int = 0


def backfill(settings: Settings, gmail: GmailClient, clf: Classifier, state: State, *, days: int = 30,
             limit: int | None = None, sheets=None, creds=None, sync_sheet: bool = True, progress=None,
             now: int | None = None) -> BackfillResult:
    """Classify the last `days` of mail into SQLite. READ-ONLY for the mailbox: no labels, no archiving,
    no Telegram, no watermark change. Each email is saved the moment it is classified, so an interrupted or
    crashed backfill loses nothing and a re-run continues where it stopped (stored mail is not re-classified;
    failed mail is retried)."""
    started = now or int(time.time())
    res = BackfillResult(run_id=state.start_run())
    status = "backfill"
    try:
        ids = gmail.list_ids(build_query(settings, started - days * 86400, None))
        res.total = len(ids)
        for mid in ids:
            if limit is not None and res.classified >= limit:
                break
            if state.get_message(mid):
                res.already_stored += 1
                continue
            e = gmail.get_email(mid, settings.max_body_chars)
            if any(s.lower() in e.sender.lower() for s in settings.excluded_senders):
                state.mark_processed([mid], res.run_id)
                res.excluded += 1
                continue
            try:
                row = {**clf.classify(e).to_row(e, "", settings.model), "run_id": res.run_id}
            except Exception as ex:
                res.failures.append(Failure(message_id=mid, subject=e.subject, internal_ts=e.internal_ts, error=str(ex)[:300]))
                continue
            state.upsert_message(row)
            state.mark_processed([mid], res.run_id)
            res.classified += 1
            if progress:
                progress(res, len(ids))
        window_rows = state.messages_since(started - days * 86400)   # includes rows saved by an earlier, interrupted run
        if sync_sheet and settings.sheet_id and window_rows:
            exporters.sync_sheets(
                sheets or exporters.build_sheets_service(creds or gmail.creds), settings.sheet_id, settings, window_rows,
                dg.TODAY_HEADER, _today_rows(settings, state, [], started), load_all=lambda: state.messages_since(0))
            res.synced = True
        if res.failures:
            status = "backfill-partial"
    except BaseException:
        status = "backfill-interrupted"
        raise
    finally:
        state.finish_run(res.run_id, status, res.classified, len(res.failures))
    return res
