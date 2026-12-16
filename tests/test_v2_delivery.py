import json

import pytest
import requests
from openpyxl import load_workbook

from gmail_digest import cli, digest as dg, exporters, pipeline
from gmail_digest.classifier import Classifier
from gmail_digest.config import load_settings
from gmail_digest.gmail_client import ReauthRequired
from gmail_digest.models import Email, Failure
from gmail_digest.state import State
from gmail_digest.telegram import MAX_ATTEMPTS, Notifier, TelegramClient, TelegramError, from_env
from fakes import FakeHTTP, FakeMailbox, FakeSheets


@pytest.fixture
def s():
    x = load_settings()
    x.sheet_id = ""
    return x


@pytest.fixture
def st(tmp_path):
    return State(tmp_path / "s.db")


def row(mid, urgency="normal", category="Personal / Other", tid=None, ts=1000, subject="subj", sender="a@x.com",
        summary="sum", tags=(), **fields):
    t = tid or "t" + mid
    return {"message_id": mid, "thread_id": t, "internal_ts": ts, "sender": sender, "subject": subject,
            "category": category, "urgency": urgency, "tags": list(tags), "summary": summary, "fields": fields,
            "permalink": f"https://mail.google.com/mail/u/0/#all/{t}", "run_id": "r1", "model": "m", "rules": []}


def build(s, rows, failures=()):
    return dg.build_digest(rows, list(failures), s, "Wed 16 Dec")


WORK, INV, NEWS, JOBS = ("Work / Action required", "Invoices / Billing", "Notifications / Newsletters", "Jobs / Hiring")


# ------------------------------------------------------------------ digest
def test_digest_orders_urgent_by_due_date_then_groups_threads(s):
    d = build(s, [
        row("a", "urgent", WORK, ts=10, deadline="2026-12-20", subject="later"),
        row("b", "urgent", WORK, ts=20, deadline="2026-12-18", subject="sooner"),
        row("c", "urgent", "Personal / Other", ts=30, subject="undated"),
        row("d1", "normal", WORK, tid="T", ts=5, subject="first"),
        row("d2", "urgent", WORK, tid="T", ts=6, subject="reply"),       # same thread: one row, urgency = max
        row("n", "noise", NEWS, ts=40)])
    assert [g.latest["subject"] for g in d.by_urgency("urgent")] == ["sooner", "later", "undated", "reply"]
    t = next(g for g in d.groups if g.thread_id == "T")
    assert t.count == 2 and t.urgency == "urgent" and t.latest["message_id"] == "d2"
    assert d.n_messages == 6 and len(d.groups) == 5


def test_markdown_sections_fields_and_collapsed_noise(s):
    d = build(s, [
        row("a", "urgent", WORK, subject="Fix [prod]", deadline="2026-12-18", action_items=["Roll back", "Notify team"], tags=["security"]),
        row("b", "normal", JOBS, jobs=[{"title": "AI Eng", "link": "https://www.linkedin.com/jobs/view/1/", "company": "ACME", "summary": None}]),
        row("c", "noise", NEWS, subject="Promo")],
        failures=[Failure(message_id="z", subject="broken", internal_ts=1, error="429")])
    md = dg.render_markdown(d, ["  line"])
    assert md.index("## Needs attention (1)") < md.index("## Worth reading (1)") < md.index("## Noise (1)")
    assert "Fix (prod)" in md                                   # brackets can't break the link
    assert "  - [ ] Roll back" in md and "deadline: 2026-12-18" in md and "#security" in md
    assert "[AI Eng](https://www.linkedin.com/jobs/view/1/) · ACME" in md
    assert "## Noise (1)\n\n- [Promo]" in md and "## Unprocessed" in md and "## Planned mailbox changes" in md


def test_telegram_message_is_compact_masked_and_escaped(s):
    d = build(s, [
        row("a", "urgent", WORK, subject="<b>Your code is 123456</b> & ref 12345678901", summary="verification code 998877 expires",
            deadline="2026-12-18"),
        row("b", "normal", INV, subject="Bill", due_date="2026-12-19"),
        row("c", "normal", "Personal / Other", subject="chat"),
        row("n1", "noise", NEWS), row("n2", "noise", NEWS), row("j", "normal", JOBS)])
    t = dg.render_telegram(d, "https://sheet/x", {"applied": 5, "archived": 2})
    for secret in ("123456", "12345678901", "998877"):
        assert secret not in t
    assert "&lt;b&gt;" in t and "<b>Your" not in t                     # untrusted HTML escaped
    assert t.count("<a href=") == 3                                     # 2 top items + sheet link
    assert "due 2026-12-18" in t and "Bill" in t and "chat" not in t.split("Also:")[0]
    assert "Also: 2 Newsletters · 1 Other · 1 Jobs" in t.replace("1 Jobs · 1 Other", "1 Other · 1 Jobs")
    assert "Mailbox: 5 labeled, 2 archived" in t and 'href="https://sheet/x"' in t


def test_telegram_caps_items_and_total_length(s):
    rows = [row(f"u{i}", "urgent", WORK, summary="word " * 80, subject="s" * 200, ts=i) for i in range(40)]
    t = dg.render_telegram(build(s, rows), max_items=20)
    shown = t.count("<a href=")
    assert len(t) <= 4000 and 3 < shown < 20                       # too long for 20: whole items were dropped
    assert t.count("<a ") == t.count("</a>") and t.count("<b>") == t.count("</b>")     # HTML never cut mid-tag
    assert f"+{40 - shown} more in the Sheet" in t
    t = dg.render_telegram(build(s, rows), max_items=3)
    assert t.count("<a href=") == 3 and "+37 more" in t


def test_telegram_heartbeat_and_failure_notice(s):
    assert "Nothing needs your attention" in dg.render_telegram(build(s, []))
    t = dg.render_telegram(build(s, [], [Failure(message_id="z", subject="b", internal_ts=1, error="e")]))
    assert "1 emails could not be classified" in t


def test_today_rows_are_formula_safe_and_limited(s):
    evil = '=HYPERLINK("http://evil","x")'
    d = build(s, [row("a", "urgent", WORK, subject=evil, sender="-bad@x.com", summary="@sum", deadline="2026-12-18")] +
              [row(f"u{i}", "urgent", WORK, ts=i) for i in range(60)])
    rows = dg.today_rows(d, limit=50)
    assert len(rows) == 50
    first = next(r for r in rows if r[5] == "2026-12-18")
    assert first[2].startswith("'=") and first[3].startswith("'-") and first[4].startswith("'@")
    assert first[8].startswith('=HYPERLINK("https://mail.google.com/') and first[8].endswith(',"open")')
    assert dg.today_rows(build(s, [row("n", "noise", NEWS)])) == []     # noise never reaches Today


# ------------------------------------------------------------------ exporters
def test_every_sheet_row_matches_its_header(s):
    rows = [row("a", "urgent", WORK, deadline="2026-12-18", action_items=["x", "y"], priority="high"),
            row("b", "normal", INV, vendor="V", amount=9.5, currency="USD", due_date="2026-12-30", link="https://p/1"),
            row("c", "normal", JOBS, jobs=[{"title": "T1", "link": "https://j/1", "company": "C", "summary": "S"},
                                           {"title": "T2", "link": "https://j/2", "company": None, "summary": None}]),
            row("d", "noise", NEWS), row("e", "normal", "Personal / Other")]
    out = exporters.sheet_rows(rows, s)
    for cat, data in out.items():
        assert all(len(r) == len(exporters.columns_for(s, cat)) for r in data), cat
    assert exporters.columns_for(s, JOBS)[-4:] == ["jobs_title", "jobs_link", "jobs_company", "jobs_summary"]
    assert [r[0] for r in out[JOBS]] == ["c#0", "c#1"] and out[JOBS][1][-4:] == ["T2", "https://j/2", "", ""]
    assert out[WORK][0][-3:] == ["x; y", "2026-12-18", "high"]
    inv = dict(zip(exporters.columns_for(s, INV), out[INV][0]))
    assert (inv["vendor"], inv["amount"], inv["due_date"]) == ("V", 9.5, "2026-12-30")


def test_xlsx_never_contains_live_formulas(s, tmp_path):
    p = tmp_path / "o.xlsx"
    exporters.write_xlsx([row("a", "normal", "Personal / Other", subject="=1+1", sender="+evil@x.com")], s, p)
    wb = load_workbook(p)
    ws = wb["Personal - Other"]
    cells = {c.value: c for r in ws.iter_rows() for c in r}
    assert "'=1+1" in cells and cells["'=1+1"].data_type != "f"
    assert [w.title for w in wb] == [exporters.tab_name(c) for c in s.categories]


# ------------------------------------------------------------------ sheets sync
def sync(fake, s, run_rows, today=None, load_all=None):
    return exporters.sync_sheets(fake, "SID", s, run_rows, dg.TODAY_HEADER, today or [], load_all)


def test_sheets_sync_is_idempotent_and_upserts(s):
    fake = FakeSheets()
    rows = [row("a", "urgent", WORK, deadline="2026-12-18"), row("b", "noise", NEWS)]
    sync(fake, s, rows)
    sizes = {t: len(v["rows"]) for t, v in fake.tabs.items()}
    assert sizes["Work - Action required"] == 2 and sizes["Notifications - Newsletters"] == 2 and "Today" in sizes
    sync(fake, s, rows)
    assert {t: len(v["rows"]) for t, v in fake.tabs.items()} == sizes                       # no duplicates

    changed = [row("a", "normal", WORK, deadline="2026-12-18")]
    sync(fake, s, changed)
    assert len(fake.rows("Work - Action required")) == 2 and fake.rows("Work - Action required")[1][5] == "normal"
    assert ("batchUpdate", "Work - Action required", "RAW") in fake.log


def test_today_tab_is_rebuilt_and_user_entered_only_there(s):
    fake = FakeSheets()
    sync(fake, s, [], today=[["urgent", "c", "s1", "a", "sum", "", "", 1, '=HYPERLINK("u","open")'],
                             ["urgent", "c", "s2", "a", "sum", "", "", 1, "x"]])
    assert len(fake.rows("Today")) == 3
    sync(fake, s, [], today=[["urgent", "c", "only", "a", "sum", "", "", 1, "x"]])
    assert [r[2] for r in fake.rows("Today")][1:] == ["only"]
    opts = {(m, t): o for m, t, o in fake.log if m in ("update", "append", "batchUpdate")}
    assert opts[("update", "Today")] == "USER_ENTERED"
    assert all(o == "RAW" for (m, t), o in opts.items() if t != "Today")


def test_changed_layout_renames_old_tab_and_rebuilds_from_stored_rows(s):
    old_tab = "Work - Action required"
    fake = FakeSheets({old_tab: [["message_id", "date", "legacy"], ["m0", "d", "kept"]]})
    stored = [row("a", "urgent", WORK, ts=1), row("older", "normal", WORK, ts=0)]
    report = sync(fake, s, [stored[0]], load_all=lambda: stored)
    assert report[WORK]["renamed_to"] == f"{old_tab} (old)"
    assert fake.rows(f"{old_tab} (old)")[1] == ["m0", "d", "kept"]                           # old data preserved
    assert [r[0] for r in fake.rows(old_tab)][1:] == ["a", "older"]                          # rebuilt from everything stored
    assert fake.rows(old_tab)[0] == exporters.columns_for(s, WORK)
    sync(fake, s, [stored[0]], load_all=lambda: stored)                                     # second run: no more renames
    assert f"{old_tab} (old 2)" not in fake.tabs


# ------------------------------------------------------------------ telegram
TOKEN = "123456:SECRET-TOKEN"


def tg(outcomes=(200,)):
    http = FakeHTTP(outcomes)
    return TelegramClient(TOKEN, "42", session=http), http


def test_client_posts_to_the_configured_chat_only():
    c, http = tg()
    c.send("hi")
    call = http.calls[0]
    assert call["url"].endswith("/sendMessage") and call["json"]["chat_id"] == "42"
    assert call["json"]["parse_mode"] == "HTML" and call["json"]["disable_web_page_preview"] is True
    assert not hasattr(c, "get_updates")                                                     # send-only


def test_client_errors_never_leak_the_token():
    c, _ = tg([requests.ConnectionError(f"Max retries exceeded with url: /bot{TOKEN}/sendMessage")])
    with pytest.raises(TelegramError) as e:
        c.send("x")
    assert "SECRET-TOKEN" not in str(e.value) and "***" in str(e.value)
    c, _ = tg([400])
    with pytest.raises(TelegramError, match="400"):
        c.send("x")


def notifier(st, outcomes=(200,)):
    c, http = tg(outcomes)
    return Notifier(st, c, max_tries=3, sleep=lambda _: None), http


def test_outbox_retries_across_runs_then_gives_up(st):
    n, http = notifier(st, [500])
    n.send("r1", "digest", "hello")
    assert len(http.calls) == 3 and st.pending_telegram()[0]["attempts"] == 3
    n.flush()                                                                                # next run
    assert len(http.calls) == MAX_ATTEMPTS and st.pending_telegram() == []                   # stops at 5 attempts


def test_outbox_delivers_after_transient_failure(st):
    n, http = notifier(st, [500, 200])
    out = n.send("r1", "digest", "hello")
    assert out == {"sent": 1, "failed": 1} and st.pending_telegram() == []


def test_stale_messages_are_dropped_not_resent(st):
    n, http = notifier(st)
    i = st.enqueue_telegram("r0", "digest", "yesterday's digest")
    st.db.execute("UPDATE telegram_outbox SET created=created-?", (3 * 86400,))
    n.flush()
    assert http.calls == [] and st.db.execute("SELECT status FROM telegram_outbox WHERE id=?", (i,)).fetchone()[0] == "expired"


def test_flush_never_raises_and_error_column_has_no_token(st, monkeypatch):
    n, http = notifier(st, [requests.ConnectionError(f"boom /bot{TOKEN}/x")])
    n.send("r", "digest", "t")
    assert "SECRET-TOKEN" not in (st.db.execute("SELECT error FROM telegram_outbox").fetchone()[0] or "")
    monkeypatch.setattr(st, "pending_telegram", lambda *_: (_ for _ in ()).throw(RuntimeError("db gone")))
    assert n.flush() == {"sent": 0, "failed": 0}


def test_alert_is_masked_and_escaped(st):
    n, http = notifier(st)
    n.alert("run failed: ValueError: bad <tag> code 987654 account 1234567890")
    text = http.calls[0]["json"]["text"]
    assert "&lt;tag&gt;" in text and "987654" not in text and "1234567890" not in text


def test_from_env_requires_enabled_and_credentials(s, st, monkeypatch):
    assert from_env(s, st) is None                                                           # disabled by default
    s.telegram_enabled = True
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert from_env(s, st) is None
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    assert isinstance(from_env(s, st), Notifier)


# ------------------------------------------------------------------ pipeline order and safety
class Replies:
    def __init__(self, replies):
        self.replies, self.models = list(replies), self

    def generate_content(self, model, contents, config):
        return type("R", (), {"text": json.dumps(self.replies.pop(0))})()


WORK_REPLY = {"category": WORK, "urgency": "urgent", "summary": "Review the doc", "tags": [],
              "action_items": ["Review"], "deadline": "2026-12-30"}
NEWS_REPLY = {"category": NEWS, "urgency": "noise", "summary": "promo", "tags": ["promo"]}


def mail(mid, subject, ts=2000):
    return Email(message_id=mid, thread_id="t" + mid, date="d", internal_ts=ts, sender=f"{mid}@x.com", subject=subject, body="b")


@pytest.fixture
def env(s, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    s.min_seconds_between_llm_calls = 0
    s.sheet_id = "SID"
    return s


def test_full_run_stores_syncs_applies_then_notifies(env, st, tmp_path):
    mb = FakeMailbox([mail("m1", "Please review"), mail("m2", "Big sale")])
    sheets, (n, http) = FakeSheets(), notifier(st)
    res = pipeline.run(env, mb, Classifier(env, client=Replies([WORK_REPLY, NEWS_REPLY])), st, apply=True,
                       out_dir=tmp_path, sheets=sheets, notifier=n)
    assert st.get_message("m1")["urgency"] == "urgent" and st.get_message("m2")["category"] == NEWS      # SQLite first
    assert [r[2] for r in sheets.rows("Today")][1:] == ["Please review"]                                 # noise not in Today
    assert len(sheets.rows("Work - Action required")) == 2
    assert res.applied == 2 and "INBOX" not in mb.msg_labels["m2"] and "STARRED" in mb.msg_labels["m1"]
    sent = http.calls[0]["json"]["text"]
    assert "Please review" in sent and "Big sale" not in sent and "Mailbox: 2 labeled, 1 archived" in sent
    assert "Open Sheet" in sent and st.is_processed("m1")


def test_sheet_failure_blocks_every_mailbox_change(env, st, tmp_path):
    mb = FakeMailbox([mail("m1", "Big sale")])
    sheets = FakeSheets()
    sheets.fail_on = "batchUpdate"
    n, http = notifier(st)
    with pytest.raises(RuntimeError, match="sheets"):
        pipeline.run(env, mb, Classifier(env, client=Replies([NEWS_REPLY])), st, apply=True, out_dir=tmp_path,
                     sheets=sheets, notifier=n)
    assert mb.modified == [] and mb.created == [] and not st.is_processed("m1") and http.calls == []
    assert st.last_runs(1)[0][3] == "error"


def test_telegram_outage_does_not_block_anything(env, st, tmp_path):
    mb = FakeMailbox([mail("m1", "Big sale")])
    n, http = notifier(st, [500])
    res = pipeline.run(env, mb, Classifier(env, client=Replies([NEWS_REPLY])), st, apply=True, out_dir=tmp_path,
                       sheets=FakeSheets(), notifier=n)
    assert res.applied == 1 and st.is_processed("m1") and st.get_watermark() is not None
    assert len(st.pending_telegram()) == 1                                                   # queued for the next run


def test_dry_run_touches_nothing_remote(env, st, tmp_path):
    mb = FakeMailbox([mail("m1", "Please review")])
    sheets, (n, http) = FakeSheets(), notifier(st)
    res = pipeline.run(env, mb, Classifier(env, client=Replies([WORK_REPLY])), st, apply=True, dry_run=True,
                       out_dir=tmp_path, sheets=sheets, notifier=n)
    assert sheets.log == [] and http.calls == [] and mb.modified == [] and st.get_message("m1") is None
    assert "Needs attention (1)" in res.md_path.read_text(encoding="utf-8") and "Please review" in res.telegram_text


def test_quiet_day_still_sends_a_heartbeat(env, st, tmp_path):
    n, http = notifier(st)
    pipeline.run(env, FakeMailbox([]), Classifier(env, client=Replies([])), st, out_dir=tmp_path,
                 sheets=FakeSheets(), notifier=n)
    assert "Nothing needs your attention" in http.calls[0]["json"]["text"]


# ------------------------------------------------------------------ CLI alerts
@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GMAIL_DIGEST_HOME", str(tmp_path))
    http = FakeHTTP()
    monkeypatch.setattr("gmail_digest.telegram.from_env",
                        lambda s, state: Notifier(state, TelegramClient(TOKEN, "42", session=http), sleep=lambda _: None))
    return http


def test_cli_alerts_on_expired_login(cli_env, monkeypatch):
    def boom():
        raise ReauthRequired("Google login expired or missing. Run: gmail-digest auth")
    monkeypatch.setattr("gmail_digest.gmail_client.GmailClient", boom)
    assert cli.main(["run"]) == 2
    assert "login expired" in cli_env.calls[0]["json"]["text"]


def test_cli_alerts_on_crashed_run(cli_env, monkeypatch):
    monkeypatch.setattr("gmail_digest.gmail_client.GmailClient", lambda: FakeMailbox())
    monkeypatch.setattr("gmail_digest.pipeline.run", lambda *a, **k: (_ for _ in ()).throw(ValueError("kaboom")))
    assert cli.main(["run"]) == 3
    assert "run failed: ValueError: kaboom" in cli_env.calls[0]["json"]["text"]
