"""Shared test doubles. FakeMailbox mimics the parts of GmailClient the pipeline and actions use,
including per-message label state and the same label-id guard as the real client."""
from gmail_digest.config import ALLOWED_SYSTEM_LABELS

SYSTEM = [{"id": i, "name": i, "type": "system"} for i in
          ("INBOX", "UNREAD", "STARRED", "IMPORTANT", "TRASH", "SPAM", "SENT", "DRAFT")]


class FakeMailbox:
    creds = None

    def __init__(self, emails=(), user_labels=(), msg_labels=None):
        self.emails = {e.message_id: e for e in emails}
        self.user_labels = [dict(l) for l in user_labels]          # [{id, name, type: 'user'}]
        self.msg_labels = {mid: list(msg_labels.get(mid, ["INBOX", "UNREAD"]) if msg_labels else ["INBOX", "UNREAD"])
                           for mid in self.emails}
        self.modified = []   # (ids, add, remove) per API call
        self.created = []    # label names created

    # reading
    def list_ids(self, q):
        self.last_query = q
        return list(self.emails)

    def get_email(self, mid, n=8000):
        e = self.emails[mid]
        return e.model_copy(update={"label_ids": list(self.msg_labels[mid])})

    def list_labels(self):
        return [*SYSTEM, *self.user_labels]

    def get_label_ids(self, ids):
        return {m: list(self.msg_labels[m]) for m in ids if m in self.msg_labels}

    # writing
    def create_label(self, name):
        lid = f"Label_{len(self.user_labels) + 1}"
        self.user_labels.append({"id": lid, "name": name, "type": "user"})
        self.created.append(name)
        return lid

    def modify(self, ids, add_ids, remove_ids):
        for lab in [*add_ids, *remove_ids]:
            if lab not in ALLOWED_SYSTEM_LABELS and not lab.startswith("Label_"):
                raise ValueError(f"refusing to modify label id {lab!r}")
        self.modified.append((list(ids), list(add_ids), list(remove_ids)))
        for m in ids:
            cur = [x for x in self.msg_labels[m] if x not in remove_ids]
            self.msg_labels[m] = cur + [x for x in add_ids if x not in cur]


# ---------------------------------------------------------------------------------------------
import re as _re


class _Req:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class FakeSheets:
    """In-memory stand-in for googleapiclient's `spreadsheets()` resource (only what the code uses)."""

    def __init__(self, tabs=None):
        self.tabs = {t: {"id": i, "rows": [list(r) for r in rows]} for i, (t, rows) in enumerate((tabs or {}).items(), 1)}
        self.log = []          # (method, tab, valueInputOption)
        self.fail_on = None    # set to a method name to make it raise
        self.validations = []  # setDataValidation requests received

    def _tab(self, rng):
        m = _re.match(r"^'(.+)'!(.+)$", rng)
        return m.group(1), m.group(2)

    def _maybe_fail(self, name):
        if self.fail_on == name:
            raise RuntimeError(f"sheets {name} failed")

    def get(self, spreadsheetId, fields=None):
        return _Req(lambda: {"sheets": [{"properties": {"title": t, "sheetId": v["id"]}} for t, v in self.tabs.items()]})

    def batchUpdate(self, spreadsheetId, body):
        def go():
            self._maybe_fail("batchUpdate")
            for r in body["requests"]:
                if "addSheet" in r:
                    title = r["addSheet"]["properties"]["title"]
                    assert title not in self.tabs, "duplicate tab"
                    self.tabs[title] = {"id": max([v["id"] for v in self.tabs.values()] + [0]) + 1, "rows": []}
                elif "setDataValidation" in r:
                    self.validations.append(r["setDataValidation"])
                elif "updateSheetProperties" in r:
                    p = r["updateSheetProperties"]["properties"]
                    old = next(t for t, v in self.tabs.items() if v["id"] == p["sheetId"])
                    assert p["title"] not in self.tabs
                    self.tabs[p["title"]] = self.tabs.pop(old)
        return _Req(go)

    def values(self):
        outer = self

        class V:
            def get(self, spreadsheetId, range):
                def go():
                    tab, spec = outer._tab(range)
                    rows = outer.tabs[tab]["rows"]
                    if spec == "1:1":
                        return {"values": [rows[0]]} if rows else {}
                    if spec == "A:A":
                        return {"values": [[r[0]] if r else [] for r in rows]} if rows else {}
                    if _re.fullmatch(r"A:[B-Z]", spec):
                        return {"values": [list(r) for r in rows]} if rows else {}
                    raise AssertionError(spec)
                return _Req(go)

            def update(self, spreadsheetId, range, valueInputOption, body):
                def go():
                    outer._maybe_fail("update")
                    tab, spec = outer._tab(range)
                    outer.log.append(("update", tab, valueInputOption))
                    rows = outer.tabs[tab]["rows"]
                    for i, v in enumerate(body["values"]):
                        if i < len(rows):
                            rows[i] = list(v)
                        else:
                            rows.append(list(v))
                return _Req(go)

            def append(self, spreadsheetId, range, valueInputOption, insertDataOption, body):
                def go():
                    outer._maybe_fail("append")
                    tab, _ = outer._tab(range)
                    outer.log.append(("append", tab, valueInputOption))
                    outer.tabs[tab]["rows"] += [list(v) for v in body["values"]]
                return _Req(go)

            def clear(self, spreadsheetId, range, body):
                def go():
                    tab, _ = outer._tab(range)
                    outer.log.append(("clear", tab, None))
                    outer.tabs[tab]["rows"] = []
                return _Req(go)

            def batchUpdate(self, spreadsheetId, body):
                def go():
                    for d in body["data"]:
                        tab, spec = outer._tab(d["range"])
                        n = int(spec[1:])
                        outer.log.append(("batchUpdate", tab, body["valueInputOption"]))
                        outer.tabs[tab]["rows"][n - 1] = list(d["values"][0])
                return _Req(go)
        return V()

    def rows(self, tab):
        return self.tabs[tab]["rows"]


class FakeHTTP:
    """requests.Session stand-in. `outcomes` = list of status codes or Exceptions, consumed in order
    (the last one repeats)."""

    def __init__(self, outcomes=(200,)):
        self.outcomes, self.calls = list(outcomes), []

    def post(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json})
        o = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(o, Exception):
            raise o
        return type("Resp", (), {"status_code": o, "text": f"body for {o}"})()
