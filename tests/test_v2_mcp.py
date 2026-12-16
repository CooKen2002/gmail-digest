import time

import pytest

from gmail_digest import actions, mcp_server as m
from gmail_digest.classification import Classified
from gmail_digest.config import load_settings
from gmail_digest.models import Email
from gmail_digest.state import State
from fakes import FakeMailbox


@pytest.fixture
def s():
    x = load_settings()
    x.sheet_id = ""
    return x


@pytest.fixture
def st(tmp_path):
    return State(tmp_path / "s.db")


def put(st, mid, category="Personal / Other", urgency="normal", subject="hello", sender="a@x.com",
        tid=None, tags=(), summary="sum", age=60):
    e = Email(message_id=mid, thread_id=tid or "t" + mid, date="d", internal_ts=int(time.time()) - age,
              sender=sender, subject=subject, body="SECRET BODY", label_ids=["INBOX", "UNREAD"])
    row = Classified(category=category, urgency=urgency, summary=summary, tags=list(tags)).to_row(e, "run1", "m")
    st.upsert_message(row)
    return e


def test_search_filters_and_hides_internals(st, s):
    put(st, "1", subject="Invoice 42", category="Work / Action required", urgency="urgent")
    put(st, "2", subject="Newsletter", urgency="noise")
    r = m.search(st, s, query="invoice")
    assert [x["message_id"] for x in r["messages"]] == ["1"]
    assert "run_id" not in r["messages"][0] and "model" not in r["messages"][0]
    assert m.search(st, s, urgency="noise")["count"] == 1
    assert "untrusted" in r["notice"]


def test_search_treats_wildcards_literally_and_validates_filters(st, s):
    put(st, "1", subject="100% off")
    put(st, "2", subject="plain")
    assert m.search(st, s, query="%")["count"] == 1
    assert m.search(st, s, query="_")["count"] == 0
    with pytest.raises(ValueError):
        m.search(st, s, category="Nope")
    with pytest.raises(ValueError):
        m.search(st, s, urgency="huge")
    with pytest.raises(ValueError):
        m.search(st, s, tag="nope")


def test_search_respects_window_and_limit(st, s):
    put(st, "old", age=86400 * 40)
    for i in range(5):
        put(st, f"n{i}")
    assert m.search(st, s, days=30)["count"] == 5
    assert m.search(st, s, days=60)["count"] == 6
    assert m.search(st, s, limit=2)["count"] == 2


def test_thread_and_digest_read_from_sqlite_without_bodies(st, s):
    put(st, "a", tid="T", age=200)
    put(st, "b", tid="T", urgency="urgent", age=100)
    t = m.thread(st, "T")
    assert [x["message_id"] for x in t["messages"]] == ["a", "b"]
    assert "SECRET BODY" not in str(t)
    with pytest.raises(ValueError):
        m.thread(st, "missing")
    md = m.todays_digest(st, s, 24)
    assert "Needs attention (1)" in md and "SECRET BODY" not in md


def test_preview_uses_current_labels_and_apply_is_single_use_and_capped(st, s):
    put(st, "1", urgency="noise")
    put(st, "2", urgency="urgent")
    box = FakeMailbox([Email(message_id=i, thread_id="t" + i, date="d", internal_ts=1, sender="a@x.com",
                             subject="x", body="b") for i in ("1", "2")])
    box.msg_labels["1"] = ["UNREAD"]  # already archived by the user: nothing to remove
    p = m.preview(st, s, box)
    by = {i["message_id"]: i for i in p["items"]}
    assert "INBOX" not in by["1"]["preview_remove"] and "STARRED" in by["2"]["preview_add"]
    assert box.modified == []  # preview never writes
    stats = actions.apply_stored_plan(p["plan_id"], box, st, s)
    assert stats["applied"] == 2 and "STARRED" in box.msg_labels["2"]
    with pytest.raises(ValueError, match="already applied"):
        actions.apply_stored_plan(p["plan_id"], box, st, s)


def test_preview_skips_messages_gone_from_gmail(st, s):
    put(st, "1")
    p = m.preview(st, s, FakeMailbox())
    assert p["count"] == 0


def test_classifier_fails_fast_on_rejected_key(s, monkeypatch):
    from gmail_digest.classifier import Classifier
    calls = []

    class Rejected(Exception):
        code = 400

    c = Classifier(s)
    monkeypatch.setattr(c, "_call", lambda e: calls.append(1) or (_ for _ in ()).throw(Rejected("API key not valid")))
    monkeypatch.setattr("time.sleep", lambda x: calls.append("slept"))
    with pytest.raises(RuntimeError, match="rejected"):
        c.raw(None)
    assert calls == [1]
