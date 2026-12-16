"""Markdown, Excel and Google Sheets exporters. Idempotent by message_id."""
from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook

from .models import Category, Failure, Record

COMMON = ["message_id", "date", "sender", "subject", "link"]
COLS = {
    Category.WORK: ["summary", "action_items", "deadline", "priority"],
    Category.INVOICE: ["vendor", "amount", "currency", "due_date", "invoice_no", "summary"],
    Category.NEWS: ["summary"],
    Category.JOBS: ["job_title", "job_link", "company", "job_summary"],
    Category.OTHER: ["summary"],
}


def rows_for(records: list[Record]) -> dict[Category, list[list]]:
    out: dict[Category, list[list]] = {c: [] for c in Category}
    for r in records:
        e, x = r.email, r.extraction
        base = [e.message_id, e.date, e.sender, e.subject, e.permalink]
        if x.category == Category.JOBS:
            for i, j in enumerate(x.jobs or []):
                out[x.category].append([f"{e.message_id}#{i}", *base[1:], j.title, j.link or "", j.company or "", j.summary or ""])
            continue
        vals = []
        for c in COLS[x.category]:
            v = getattr(x, c)
            vals.append("; ".join(v) if isinstance(v, list) else ("" if v is None else v))
        out[x.category].append([*base, *vals])
    return out


def headers(c: Category) -> list[str]:
    return COMMON + COLS[c]


def write_markdown(records: list[Record], failures: list[Failure], path: Path, title: str) -> None:
    lines = [f"# Email digest — {title}", f"{len(records)} processed, {len(failures)} unprocessed", ""]
    for c in Category:
        rs = [r for r in records if r.extraction.category == c]
        if not rs:
            continue
        lines += [f"## {c.value} ({len(rs)})", ""]
        for r in rs:
            x = r.extraction
            lines.append(f"- **{r.email.subject}** — {r.email.sender} · [open]({r.email.permalink})")
            lines.append(f"  - {x.summary}")
            if x.deadline:
                lines.append(f"  - Deadline: {x.deadline}")
            for a in x.action_items:
                lines.append(f"  - [ ] {a}")
            if c == Category.INVOICE and (x.amount is not None):
                lines.append(f"  - {x.vendor or ''} {x.amount} {x.currency or ''} due {x.due_date or '?'}")
            for j in x.jobs:
                lines.append(f"  - Job: [{j.title}]({j.link or ''}) {j.company or ''} — {j.summary or ''}")
        lines.append("")
    if failures:
        lines += ["## Unprocessed", ""] + [f"- {f.subject} (`{f.message_id}`): {f.error}" for f in failures]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def append_footer(path: Path, heading: str, lines: list[str]) -> None:
    """Add a section (e.g. the planned mailbox changes) to an existing Markdown digest."""
    with path.open("a", encoding="utf-8") as f:
        f.write("\n" + heading + "\n\n" + "\n".join(lines) + "\n")


def write_xlsx(records: list[Record], path: Path) -> None:
    wb = Workbook()
    wb.remove(wb.active)
    for c, rows in rows_for(records).items():
        ws = wb.create_sheet(c.value.replace("/", "-")[:31])
        ws.append(headers(c))
        for row in rows:
            ws.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def upsert_sheets(records: list[Record], sheet_id: str, creds) -> None:
    from googleapiclient.discovery import build
    svc = build("sheets", "v4", credentials=creds, cache_discovery=False).spreadsheets()
    existing = {s["properties"]["title"] for s in svc.get(spreadsheetId=sheet_id).execute()["sheets"]}
    for c, rows in rows_for(records).items():
        tab = c.value.replace("/", "-")[:31]
        if tab not in existing:
            svc.batchUpdate(spreadsheetId=sheet_id, body={"requests": [{"addSheet": {"properties": {"title": tab}}}]}).execute()
            svc.values().update(spreadsheetId=sheet_id, range=f"'{tab}'!A1", valueInputOption="RAW",
                                body={"values": [headers(c)]}).execute()
        if not rows:
            continue
        keys = svc.values().get(spreadsheetId=sheet_id, range=f"'{tab}'!A:A").execute().get("values", [])
        index = {k[0]: i + 1 for i, k in enumerate(keys) if k}
        new = []
        for row in rows:
            if row[0] in index:
                svc.values().update(spreadsheetId=sheet_id, range=f"'{tab}'!A{index[row[0]]}",
                                    valueInputOption="RAW", body={"values": [row]}).execute()
            else:
                new.append(row)
        if new:
            svc.values().append(spreadsheetId=sheet_id, range=f"'{tab}'!A1", valueInputOption="RAW",
                                insertDataOption="INSERT_ROWS", body={"values": new}).execute()
