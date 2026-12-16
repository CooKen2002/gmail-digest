"""Orchestration: fetch -> clean -> classify -> export -> (optional) mutate -> commit state."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import actions, exporters
from .classifier import Classifier
from .config import PROJECT_ROOT, Settings
from .gmail_client import GmailClient
from .labels import LabelResolver
from .models import Category, Extraction, Failure, Record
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


def build_query(settings: Settings, after: int, before: int | None) -> str:
    q = f"{settings.base_query} after:{after}"
    return f"{q} before:{before}" if before else q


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
            c = clf.classify(e)
            records.append(Record(email=e, extraction=c.to_legacy(),
                                  classified=c.to_row(e, "", settings.model)))
        except Exception as ex:
            failures.append(Failure(message_id=mid, subject=e.subject, internal_ts=e.internal_ts, error=str(ex)[:300]))
    return records, failures, skipped


def run(settings: Settings, gmail: GmailClient, clf: Classifier, state: State, *,
        after: int | None = None, before: int | None = None, apply: bool = False,
        dry_run: bool = False, include_processed: bool = False, out_dir: Path | None = None, creds=None) -> RunResult:
    """dry_run: no Sheets, no state commit, no mutations. apply: mutate only if zero failures."""
    started = int(time.time())
    explicit = after is not None
    after = after if explicit else (state.get_watermark() or started - 86400)
    res = RunResult(window=(after, before or started))
    res.run_id = state.start_run()
    try:
        res.records, res.failures, skipped = collect(settings, gmail, clf, state, after, before,
                                                  skip_processed=not (dry_run and include_processed))
        out = (out_dir or PROJECT_ROOT / "digests")
        stamp = datetime.fromtimestamp(started).strftime("%Y-%m-%d_%H%M")
        res.md_path = out / f"{stamp}.md"
        exporters.write_markdown(res.records, res.failures, res.md_path, stamp)
        exporters.write_xlsx(res.records, out / f"{stamp}.xlsx")
        res.plan = actions.build_plan(res.records, settings, LabelResolver(gmail.list_labels(), settings))
        exporters.append_footer(res.md_path, "## Planned mailbox changes", actions.describe_plan(res.plan))
        if dry_run:
            state.finish_run(res.run_id, "dry-run", len(res.records), len(res.failures))
            return res
        for r in res.records:  # SQLite is the source of truth; written before Sheets or any mailbox change
            if r.classified:
                state.upsert_message({**r.classified, "run_id": res.run_id})
        if settings.sheet_id and res.records:
            exporters.upsert_sheets(res.records, settings.sheet_id, creds or gmail.creds)
        if apply and not res.failures:
            res.apply_stats = actions.apply_plan(res.plan, gmail, state, settings, res.run_id, f"run:{res.run_id}")
            res.applied = res.apply_stats["applied"]
        state.mark_processed([r.email.message_id for r in res.records] + skipped, res.run_id)
        if not explicit and before is None:  # only default-window runs move the watermark
            wm = min((f.internal_ts for f in res.failures), default=started + 1) - 1 if res.failures else started
            state.set_watermark(wm)
        state.finish_run(res.run_id, "partial" if res.failures else "ok", len(res.records), len(res.failures),
                         applied=res.applied)
    except Exception as ex:
        state.finish_run(res.run_id, "error", len(res.records), len(res.failures), str(ex)[:300])
        raise
    return res
