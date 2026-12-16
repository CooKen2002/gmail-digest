"""Excel and Google Sheets exporters. Input is always stored rows (SQLite `messages` shape).

Columns come from config, so adding a field to a category adds a column. Sheets writes are idempotent:
rows are upserted by key (message_id, or message_id#n for table rows) and the 'Today' tab is rebuilt.
A tab whose header no longer matches is renamed, never overwritten."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from openpyxl import Workbook

from .config import Settings
from .digest import safe_cell

BASE_COLUMNS = ["message_id", "received", "sender", "subject", "link", "urgency", "tags", "summary"]
TODAY_TAB = "Today"


def tab_name(category: str) -> str:
    return category.replace("/", "-")[:31]


def columns_for(s: Settings, category: str) -> list[str]:
    cols = list(BASE_COLUMNS)
    for f in s.categories[category].fields:
        cols += [f"{f.name}_{c.name}" for c in f.columns] if f.type == "table" else [f.name]
    return cols


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, list):
        return "; ".join(str(x) for x in v)
    return v


def sheet_rows(rows: list[dict], s: Settings) -> dict[str, list[list]]:
    """{category: [row, ...]}; a category with a table field yields one sheet row per table row."""
    out: dict[str, list[list]] = {c: [] for c in s.categories}
    for r in rows:
        cat = r["category"]
        if cat not in out:
            continue
        base = [r["message_id"], datetime.fromtimestamp(r["internal_ts"]).strftime("%Y-%m-%d %H:%M"), r["sender"],
                r["subject"], r["permalink"], r["urgency"], ", ".join(r["tags"]), r["summary"]]
        fields = s.categories[cat].fields
        table = next((f for f in fields if f.type == "table"), None)
        scalars = [_cell(r["fields"].get(f.name)) for f in fields if f.type != "table"]
        if table is None:
            out[cat].append([*base, *scalars])
            continue
        # keep configured column order: scalars before/after the table exactly as in columns_for()
        items = r["fields"].get(table.name) or [{}]
        for i, item in enumerate(items):
            row, si = [], iter(scalars)
            for f in fields:
                row += [_cell(item.get(c.name)) for c in f.columns] if f.type == "table" else [next(si)]
            out[cat].append([f"{r['message_id']}#{i}" if r["fields"].get(table.name) else r["message_id"], *base[1:], *row])
    return out


# ------------------------------------------------------------------------------- Excel
def write_xlsx(rows: list[dict], s: Settings, path: Path) -> None:
    wb = Workbook()
    wb.remove(wb.active)
    for cat, data in sheet_rows(rows, s).items():
        ws = wb.create_sheet(tab_name(cat))
        ws.append(columns_for(s, cat))
        for row in data:
            ws.append([safe_cell(c) for c in row])   # untrusted text must never become an Excel formula
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


# ------------------------------------------------------------------------------- Google Sheets
def build_sheets_service(creds):
    from googleapiclient.discovery import build
    return build("sheets", "v4", credentials=creds, cache_discovery=False).spreadsheets()


class SheetsSync:
    def __init__(self, svc, sheet_id: str):
        self.svc, self.id = svc, sheet_id
        self.tabs = {p["properties"]["title"]: p["properties"]["sheetId"]
                     for p in svc.get(spreadsheetId=sheet_id, fields="sheets.properties").execute()["sheets"]}

    def _batch(self, requests: list[dict]) -> None:
        self.svc.batchUpdate(spreadsheetId=self.id, body={"requests": requests}).execute()

    def _create(self, tab: str) -> None:
        self._batch([{"addSheet": {"properties": {"title": tab, "gridProperties": {"frozenRowCount": 1}}}}])
        self.tabs[tab] = -1  # real id not needed again in this run

    def _rename_aside(self, tab: str) -> str:
        new, n = f"{tab} (old)", 2
        while new in self.tabs:
            new, n = f"{tab} (old {n})", n + 1
        self._batch([{"updateSheetProperties": {"properties": {"sheetId": self.tabs[tab], "title": new}, "fields": "title"}}])
        self.tabs[new] = self.tabs.pop(tab)
        return new

    def _get(self, rng: str) -> list[list]:
        return self.svc.values().get(spreadsheetId=self.id, range=rng).execute().get("values", [])

    def upsert(self, tab: str, header: list[str], rows: list[list], load_all=None) -> dict:
        """Returns {"created": bool, "renamed_to": str|None, "updated": n, "appended": n}."""
        info = {"created": False, "renamed_to": None, "updated": 0, "appended": 0}
        if tab in self.tabs:
            existing = (self._get(f"'{tab}'!1:1") or [[]])[0]
            if existing != header:
                info["renamed_to"] = self._rename_aside(tab)
                if load_all:
                    rows = load_all()       # layout changed: rebuild the whole tab from stored rows
        if tab not in self.tabs:
            self._create(tab)
            info["created"] = True
            self.svc.values().update(spreadsheetId=self.id, range=f"'{tab}'!A1", valueInputOption="RAW",
                                     body={"values": [header]}).execute()
        if not rows:
            return info
        keys = {k[0]: i + 1 for i, k in enumerate(self._get(f"'{tab}'!A:A")) if k}
        upd = [{"range": f"'{tab}'!A{keys[r[0]]}", "values": [r]} for r in rows if r[0] in keys]
        new = [r for r in rows if r[0] not in keys]
        if upd:
            self.svc.values().batchUpdate(spreadsheetId=self.id, body={"valueInputOption": "RAW", "data": upd}).execute()
        if new:
            self.svc.values().append(spreadsheetId=self.id, range=f"'{tab}'!A1", valueInputOption="RAW",
                                     insertDataOption="INSERT_ROWS", body={"values": new}).execute()
        info["updated"], info["appended"] = len(upd), len(new)
        return info

    def append_new(self, tab: str, header: list[str], rows: list[list]) -> dict:
        """Append rows whose key (column A) is not in the tab yet. Existing rows are NEVER touched, so human
        edits (e.g. golden-set corrections) survive. Raises if the tab exists with a different header."""
        created = False
        if tab not in self.tabs:
            self._create(tab)
            self.svc.values().update(spreadsheetId=self.id, range=f"'{tab}'!A1", valueInputOption="RAW",
                                     body={"values": [header]}).execute()
            created = True
        else:
            existing = (self._get(f"'{tab}'!1:1") or [[]])[0]
            if existing != header:
                raise ValueError(f"tab {tab!r} has a different header than expected; refusing to write into it")
        have = {k[0] for k in self._get(f"'{tab}'!A:A") if k}
        new = [r for r in rows if r[0] not in have]
        if new:
            self.svc.values().append(spreadsheetId=self.id, range=f"'{tab}'!A1", valueInputOption="RAW",
                                     insertDataOption="INSERT_ROWS", body={"values": new}).execute()
        return {"created": created, "added": len(new), "existing": len(rows) - len(new)}

    def set_dropdowns(self, tab: str, columns: dict[int, list[str]], last_row: int = 1000) -> None:
        """Dropdown validation (0-based column index -> allowed values) for rows 2..last_row."""
        sid = self.svc.get(spreadsheetId=self.id, fields="sheets.properties").execute()["sheets"]
        sid = next(s["properties"]["sheetId"] for s in sid if s["properties"]["title"] == tab)
        self._batch([{"setDataValidation": {
            "range": {"sheetId": sid, "startRowIndex": 1, "endRowIndex": last_row, "startColumnIndex": c, "endColumnIndex": c + 1},
            "rule": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": v} for v in vals]},
                     "showCustomUi": True, "strict": False}}} for c, vals in columns.items()])

    def keys(self, tab: str) -> set[str]:
        """Column-A values of a tab (empty set if the tab does not exist)."""
        return {k[0] for k in self._get(f"'{tab}'!A:A") if k} if tab in self.tabs else set()

    def read_all(self, tab: str, last_col: str) -> list[list]:
        return self._get(f"'{tab}'!A:{last_col}")

    def rebuild_today(self, header: list[str], rows: list[list]) -> None:
        """Replace the whole 'Today' tab. USER_ENTERED so the link column is clickable; callers must pass
        formula-safe cells (digest.today_rows does)."""
        if TODAY_TAB not in self.tabs:
            self._create(TODAY_TAB)
        self.svc.values().clear(spreadsheetId=self.id, range=f"'{TODAY_TAB}'!A:Z", body={}).execute()
        self.svc.values().update(spreadsheetId=self.id, range=f"'{TODAY_TAB}'!A1", valueInputOption="USER_ENTERED",
                                 body={"values": [header, *rows]}).execute()


def sync_sheets(svc, sheet_id: str, s: Settings, run_rows: list[dict], today_header: list[str],
                today: list[list], load_all=None) -> dict:
    """Upsert this run's rows into per-category tabs and rebuild 'Today'. `load_all()` returns every stored
    row; it is only called if a tab's layout changed and must be rebuilt."""
    sync = SheetsSync(svc, sheet_id)
    this_run = sheet_rows(run_rows, s)
    report = {}
    for cat in s.categories:
        full = (lambda c=cat: sheet_rows(load_all(), s)[c]) if load_all else None
        report[cat] = sync.upsert(tab_name(cat), columns_for(s, cat), this_run[cat], load_all=full)
    sync.rebuild_today(today_header, today)
    return report
