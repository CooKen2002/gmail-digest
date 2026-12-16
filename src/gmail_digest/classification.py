"""Deterministic post-processing of the model's answer. No LLM, no network.

Order: row hygiene -> required-field fallback -> config rules -> prune fields that do not belong
to the final category -> deadline-driven urgency. Every change is recorded in `Classified.rules`."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

from .config import CORE_FIELDS, FieldDef, Settings
from .models import Email

URGENCY_RANK = {"noise": 0, "normal": 1, "urgent": 2}
OVERDUE_GRACE_DAYS = 30  # a date this far in the past still counts as "needs attention"


@dataclass
class Classified:
    category: str
    urgency: str
    tags: list[str] = field(default_factory=list)
    summary: str = ""
    fields: dict = field(default_factory=dict)   # configured fields only (action_items, jobs, amount, ...)
    rules: list[str] = field(default_factory=list)  # audit trail of deterministic changes

    def to_legacy(self):
        """Adapter for the v1 exporters/actions (removed once phases 3-4 read from SQLite)."""
        from .models import Category, Extraction, Job
        f = self.fields
        try:
            cat = Category(self.category)
        except ValueError:
            cat = Category.OTHER
        jobs = []
        for row in f.get("jobs") or []:
            if row.get("title"):
                jobs.append(Job(title=row["title"], link=row.get("link"), company=row.get("company"),
                                summary=row.get("summary")))
        return Extraction(
            category=cat, summary=self.summary, action_items=f.get("action_items") or [],
            deadline=f.get("deadline"), priority=f.get("priority"), vendor=f.get("vendor"),
            amount=f.get("amount"), currency=f.get("currency"), due_date=f.get("due_date"),
            invoice_no=f.get("invoice_no"), link=f.get("link"), jobs=jobs)

    def to_row(self, e: Email, run_id: str, model: str) -> dict:
        """Shape stored in SQLite `messages`."""
        return {"message_id": e.message_id, "thread_id": e.thread_id, "internal_ts": e.internal_ts,
                "sender": e.sender, "subject": e.subject, "category": self.category, "urgency": self.urgency,
                "tags": self.tags, "summary": self.summary, "fields": self.fields, "permalink": e.permalink,
                "run_id": run_id, "model": model, "rules": self.rules}


def _all_fields(s: Settings) -> dict[str, FieldDef]:
    out: dict[str, FieldDef] = {}
    for c in s.categories.values():
        for f in c.fields:
            out.setdefault(f.name, f)
    return out


def _empty(f: FieldDef):
    return [] if f.type in ("list", "table") else None


def _clean_rows(f: FieldDef, rows, blocklist: list[re.Pattern]) -> list[dict]:
    kept = []
    for row in rows or []:
        if any(c.required and not row.get(c.name) for c in f.columns):
            continue
        if any(row.get(c.name) and b.search(str(row[c.name])) for c in f.columns if c.type == "url" for b in blocklist):
            continue
        kept.append(row)
    return kept


def _days_until(value, today: date) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        return (datetime.fromisoformat(value.strip()[:10]).date() - today).days
    except ValueError:
        return None


def postprocess(e: Email, raw: dict, s: Settings, today: date | None = None) -> Classified:
    """raw: the validated model output as a plain dict (category/urgency/tags/summary + configured fields)."""
    today = today or date.today()
    defs = _all_fields(s)
    blocklist = [re.compile(p, re.I) for p in s.link_blocklist]
    audit: list[str] = []

    cat, urgency = raw["category"], raw["urgency"]
    tags = list(raw.get("tags") or [])
    fields = {n: raw.get(n, _empty(f)) for n, f in defs.items()}
    for n, f in defs.items():
        if f.type == "table":
            cleaned = _clean_rows(f, fields[n], blocklist)
            if len(cleaned) != len(fields[n] or []):
                audit.append(f"dropped {len(fields[n]) - len(cleaned)} invalid {n} row(s)")
            fields[n] = cleaned

    need = s.categories[cat].requires
    if need and not fields.get(need) and s.fallback_category:
        audit.append(f"{cat} has no {need}: -> {s.fallback_category}")
        cat = s.fallback_category

    set_cat = set_urg = False
    for i, r in enumerate(s.rules):
        val = e.sender if r.get("field") == "sender" else e.subject
        if not re.search(r["pattern"], val, re.I):
            continue
        changed = []
        if r.get("category") and not set_cat:
            set_cat = True
            if r["category"] != cat:
                cat = r["category"]
                changed.append(f"category={cat}")
        if r.get("urgency") and not set_urg:
            set_urg = True
            if r["urgency"] != urgency:
                urgency = r["urgency"]
                changed.append(f"urgency={urgency}")
        for t in r.get("add_tags", []):
            if t not in tags:
                tags.append(t)
                changed.append(f"+tag {t}")
        for n in r.get("clear_fields", []):
            if fields.get(n):
                fields[n] = _empty(defs[n])
                changed.append(f"cleared {n}")
        if changed:
            audit.append(f"rules[{i}]: " + ", ".join(changed))

    allowed = {f.name for f in s.categories[cat].fields}
    for n, f in defs.items():
        if n not in allowed and fields.get(n):
            fields[n] = _empty(f)

    if urgency != "urgent":
        for f in s.categories[cat].fields:
            if f.type != "date":
                continue
            d = _days_until(fields.get(f.name), today)
            if d is not None and -OVERDUE_GRACE_DAYS <= d <= s.urgent_within_days:
                audit.append(f"{f.name} in {d}d: urgency {urgency}->urgent")
                urgency = "urgent"
                break

    floor = s.categories[cat].min_urgency
    if floor and URGENCY_RANK[urgency] < URGENCY_RANK[floor]:
        audit.append(f"{cat} floor: urgency {urgency}->{floor}")
        urgency = floor

    assert set(fields).isdisjoint(CORE_FIELDS)
    return Classified(category=cat, urgency=urgency, tags=tags, summary=raw.get("summary", ""),
                      fields=fields, rules=audit)
