"""Digest rendering from stored rows (SQLite `messages` shape). Pure functions, no I/O.

Layout, most important first:  Needs attention (urgent threads)  >  Worth reading (normal, by category)
>  Noise (collapsed to one line each).  One row per Gmail thread: the newest message, at the thread's
highest urgency.  Telegram gets only the top items plus counts; secrets and long numbers are masked."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from .classification import URGENCY_RANK
from .cleaning import redact_secrets
from .config import Settings
from .models import Failure
from .threads import ThreadGroup, group_threads

EMOJI = {"urgent": "🔴", "normal": "🟡", "noise": "⚪"}
TELEGRAM_LIMIT = 4000  # hard cap is 4096 characters per message
TODAY_HEADER = ["urgency", "category", "subject", "sender", "summary", "due", "tags", "messages", "open"]


# ---------------------------------------------------------------- helpers
def due_date(row: dict, s: Settings) -> date | None:
    """Earliest date-typed field value of the row's category (deadline, due_date, ...)."""
    cat = s.categories.get(row["category"])
    best = None
    for f in (cat.fields if cat else []):
        v = row["fields"].get(f.name) if f.type == "date" else None
        if isinstance(v, str):
            try:
                d = datetime.fromisoformat(v.strip()[:10]).date()
            except ValueError:
                continue
            best = d if best is None or d < best else best
    return best


def safe_cell(v):
    """Neutralize spreadsheet formula injection: email subjects/senders are untrusted."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def mask(text: str) -> str:
    """For anything leaving the machine through Telegram: codes and long digit runs are hidden."""
    return re.sub(r"\d{6,}", "[num]", redact_secrets(text or ""))


def _trunc(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _md(text: str) -> str:
    return (text or "").replace("[", "(").replace("]", ")").replace("\n", " ")


# ---------------------------------------------------------------- model
@dataclass
class Digest:
    title: str
    settings: Settings
    groups: list[ThreadGroup]
    failures: list[Failure] = field(default_factory=list)
    n_messages: int = 0

    def by_urgency(self, level: str) -> list[ThreadGroup]:
        return [g for g in self.groups if g.urgency == level]

    def top_items(self) -> list[ThreadGroup]:
        """Urgent threads, then normal ones in `highlight` categories (actionable work, bills)."""
        hl = {n for n, c in self.settings.categories.items() if c.highlight}
        return self.by_urgency("urgent") + [g for g in self.by_urgency("normal") if g.latest["category"] in hl]


def build_digest(rows: list[dict], failures: list[Failure], settings: Settings, title: str) -> Digest:
    def key(g: ThreadGroup):
        d = due_date(g.latest, settings)
        return (-URGENCY_RANK[g.urgency], d or date.max, -g.latest["internal_ts"])
    groups = sorted(group_threads(rows), key=key)
    return Digest(title=title, settings=settings, groups=groups, failures=list(failures), n_messages=len(rows))


# ---------------------------------------------------------------- markdown
def _field_lines(g: ThreadGroup, s: Settings) -> list[str]:
    row, out = g.latest, []
    cat = s.categories.get(row["category"])
    for f in (cat.fields if cat else []):
        v = row["fields"].get(f.name)
        if v in (None, "", [], {}):
            continue
        if f.type == "table":
            for r in v:
                urls = [r[c.name] for c in f.columns if c.type == "url" and r.get(c.name)]
                texts = [str(r[c.name]) for c in f.columns if c.type != "url" and r.get(c.name)]
                head = f"[{_md(texts[0])}]({urls[0]})" if texts and urls else (texts[0] if texts else urls[0])
                out.append(f"  - {f.name}: " + " · ".join([head, *[_md(t) for t in texts[1:]]]))
        elif f.type == "list":
            out += [f"  - [ ] {_md(x)}" for x in v] if f.name == "action_items" else [f"  - {f.name}: {'; '.join(v)}"]
        else:
            out.append(f"  - {f.name}: {v}")
    return out


def _item(g: ThreadGroup, s: Settings) -> list[str]:
    r = g.latest
    tags = " ".join(f"#{t}" for t in r["tags"])
    more = f" ({g.count} messages)" if g.count > 1 else ""
    lines = [f"- {EMOJI[g.urgency]} **[{_md(r['subject'])}]({r['permalink']})** — {r['sender']}{more} · {r['category']} {tags}".rstrip(),
             f"  - {r['summary']}"]
    return lines + _field_lines(g, s)


def render_markdown(d: Digest, plan_lines: list[str] | None = None) -> str:
    s = d.settings
    u, n, z = (d.by_urgency(x) for x in ("urgent", "normal", "noise"))
    out = [f"# Email digest — {d.title}",
           f"{d.n_messages} emails in {len(d.groups)} threads · {len(u)} need attention · {len(n)} to read · {len(z)} noise"
           + (f" · ⚠️ {len(d.failures)} unprocessed" if d.failures else ""), ""]
    out.append(f"## Needs attention ({len(u)})\n")
    out += [ln for g in u for ln in _item(g, s)] or ["_Nothing urgent._"]
    out.append(f"\n## Worth reading ({len(n)})\n")
    for cat in s.categories:
        gs = [g for g in n if g.latest["category"] == cat]
        if gs:
            out += [f"### {cat} ({len(gs)})", ""] + [ln for g in gs for ln in _item(g, s)] + [""]
    out.append(f"## Noise ({len(z)})\n")
    out += [f"- [{_md(g.latest['subject'])}]({g.latest['permalink']}) — {g.latest['sender']}" for g in z] or ["_None._"]
    if d.failures:
        out += ["", "## Unprocessed", ""] + [f"- {_md(f.subject)} (`{f.message_id}`): {f.error}" for f in d.failures]
    if plan_lines:
        out += ["", "## Planned mailbox changes", ""] + plan_lines
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- telegram
def render_telegram(d: Digest, sheet_url: str = "", applied: dict | None = None, max_items: int | None = None) -> str:
    """One compact HTML message: top items, counts, link. Everything dynamic is masked then escaped.
    If it would exceed Telegram's limit, whole items are dropped (never cut mid-tag: malformed HTML is
    rejected by Telegram)."""
    s = d.settings
    top = d.top_items()
    for shown in range(min(max_items or s.telegram_max_items, len(top)), -1, -1):
        text = _telegram_text(d, top, shown, sheet_url, applied)
        if len(text) <= TELEGRAM_LIMIT:
            return text
    return text


def _telegram_text(d: Digest, top: list[ThreadGroup], shown: int, sheet_url: str, applied: dict | None) -> str:
    s = d.settings
    u, n, z = (d.by_urgency(x) for x in ("urgent", "normal", "noise"))
    esc = lambda t: html.escape(t, quote=False)
    lines = [f"<b>📬 Digest {esc(d.title)}</b> — {len(u)} need attention, {len(n)} to read, {len(z)} noise", ""]
    for g in top[:shown]:
        r = g.latest
        due = due_date(r, s)
        lines.append(f'{EMOJI[g.urgency]} <a href="{html.escape(r["permalink"], quote=True)}">{esc(_trunc(mask(r["subject"]), 70))}</a>')
        lines.append("   " + esc(_trunc(mask(r["sender"]), 40) + " · " + _trunc(mask(r["summary"]), 110)
                                  + (f" · due {due.isoformat()}" if due else "")))
    if len(top) > shown:
        lines.append(f"+{len(top) - shown} more in the Sheet")
    if not top:
        lines.append("Nothing needs your attention.")
    top_ids = {id(g) for g in top}   # overflow is already covered by "+N more", so it is not counted again
    rest: dict[str, int] = {}
    for g in d.groups:
        if id(g) not in top_ids:
            lab = s.categories[g.latest["category"]].label if g.latest["category"] in s.categories else g.latest["category"]
            rest[lab] = rest.get(lab, 0) + 1
    if rest:
        lines += ["", "Also: " + esc(" · ".join(f"{v} {k}" for k, v in sorted(rest.items(), key=lambda kv: (-kv[1], kv[0]))))]
    if applied and applied.get("applied"):
        lines.append(f"Mailbox: {applied['applied']} labeled, {applied.get('archived', 0)} archived")
    if d.failures:
        lines.append(f"⚠️ {len(d.failures)} emails could not be classified; mailbox left unchanged")
    if sheet_url:
        lines.append(f'<a href="{html.escape(sheet_url, quote=True)}">Open Sheet</a>')
    return "\n".join(lines)


# ---------------------------------------------------------------- "Today" tab
def today_rows(d: Digest, limit: int = 50) -> list[list]:
    """Mobile-first rows: top items only, most urgent first. All text cells are formula-safe."""
    out = []
    for g in d.top_items()[:limit]:
        r = g.latest
        due = due_date(r, d.settings)
        link = '=HYPERLINK("%s","open")' % r["permalink"].replace('"', "%22")
        out.append([r["urgency"], safe_cell(r["category"]), safe_cell(r["subject"]), safe_cell(r["sender"]),
                    safe_cell(r["summary"]), due.isoformat() if due else "", safe_cell(", ".join(r["tags"])),
                    g.count, link])
    return out
