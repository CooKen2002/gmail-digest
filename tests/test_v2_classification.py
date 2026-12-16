import json
from datetime import date

import pytest

from gmail_digest import pipeline
from gmail_digest.classification import postprocess
from gmail_digest.classifier import Classifier, build_prompt, build_system
from gmail_digest.config import load_settings
from gmail_digest.models import Email
from gmail_digest.state import State
from gmail_digest.threads import group_threads

TODAY = date(2026, 12, 16)


@pytest.fixture
def s():
    x = load_settings()
    x.sheet_id = ""  # never touch the real Sheet
    return x


def mail(subject="hello", sender="a@x.com", mid="m1", tid="t1", ts=1000, body="b"):
    return Email(message_id=mid, thread_id=tid, date="d", internal_ts=ts, sender=sender, subject=subject, body=body)


def raw(category="Personal / Other", urgency="normal", **kw):
    return {"category": category, "urgency": urgency, "tags": [], "summary": "s", **kw}


def test_feed_rows_and_linkless_rows_are_dropped_and_empty_jobs_fall_back(s):
    r = raw("Jobs / Hiring", jobs=[
        {"title": "Feed post", "link": "https://www.linkedin.com/feed/update/urn:li:activity:1"},
        {"title": "No link", "link": None},
        {"title": "Real", "link": "https://www.linkedin.com/jobs/view/1/"}])
    c = postprocess(mail(), r, s, TODAY)
    assert c.category == "Jobs / Hiring" and [j["title"] for j in c.fields["jobs"]] == ["Real"]
    assert any("dropped 2" in a for a in c.rules)
    only_feed = raw("Jobs / Hiring", jobs=[{"title": "F", "link": "https://x.com/posts/1"}])
    c = postprocess(mail(), only_feed, s, TODAY)
    assert c.category == s.fallback_category and c.fields["jobs"] == []


def test_rules_override_category_urgency_tags_and_clear_fields(s):
    llm = raw("Work / Action required", "urgent", action_items=["Enter code"], deadline="2026-12-16", priority="high")
    c = postprocess(mail("Verify your email address"), llm, s, TODAY)
    assert c.category == "Notifications / Newsletters" and c.urgency == "noise"
    assert c.fields["action_items"] == [] and c.fields["deadline"] is None   # cleared, not just ignored
    assert any(a.startswith("rules[0]") for a in c.rules)

    c = postprocess(mail("[GitHub] A third-party OAuth application has been added to your account"),
                    raw("Notifications / Newsletters", "normal"), s, TODAY)
    assert c.category == "Work / Action required" and c.urgency == "urgent" and "security" in c.tags

    c = postprocess(mail("Zoro Wallpapers", sender="recommendations@discover.pinterest.com"),
                    raw("Personal / Other", "normal"), s, TODAY)
    assert (c.category, c.urgency, c.tags) == ("Notifications / Newsletters", "noise", ["promo"])

    c = postprocess(mail("lunch?"), raw(), s, TODAY)       # no rule matches: model output stands
    assert (c.category, c.urgency, c.rules) == ("Personal / Other", "normal", [])


def test_first_matching_rule_wins_per_attribute_but_tags_accumulate(s):
    s.rules = [
        {"field": "subject", "pattern": "x", "urgency": "noise", "add_tags": ["promo"]},
        {"field": "subject", "pattern": "x", "urgency": "urgent", "category": "Invoices / Billing", "add_tags": ["billing"]},
    ]
    c = postprocess(mail("x"), raw("Personal / Other", "normal"), s, TODAY)
    assert c.urgency == "noise" and c.category == "Invoices / Billing" and c.tags == ["promo", "billing"]


def test_fields_foreign_to_final_category_are_pruned(s):
    c = postprocess(mail("Pinterest", sender="x@pinterest.com"),
                    raw("Invoices / Billing", vendor="V", amount=5.0, link="https://a.com"), s, TODAY)
    assert c.category == "Notifications / Newsletters" and c.fields["vendor"] is None and c.fields["amount"] is None


@pytest.mark.parametrize("deadline,expected", [
    ("2026-12-18", "urgent"),         # 2 days away
    ("2026-12-19T09:00", "urgent"),   # edge: exactly 3 days, time part ignored
    ("2026-12-20", "normal"),         # 4 days away
    ("2026-11-20", "urgent"),         # 26 days overdue still counts
    ("2026-10-01", "normal"),         # long past
    ("next friday", "normal"),        # unparseable -> never guessed
    (None, "normal"),
])
def test_deadline_proximity_escalates_but_never_lowers(s, deadline, expected):
    c = postprocess(mail(), raw("Work / Action required", "normal", deadline=deadline), s, TODAY)
    assert c.urgency == expected
    c2 = postprocess(mail(), raw("Work / Action required", "urgent", deadline="2027-06-01"), s, TODAY)
    assert c2.urgency == "urgent"


def test_invoice_due_date_escalates(s):
    c = postprocess(mail(), raw("Invoices / Billing", "normal", due_date="2026-12-17", amount=10.0), s, TODAY)
    assert c.urgency == "urgent" and any("due_date" in a for a in c.rules)


def test_legacy_adapter_feeds_v1_exporters(s):
    c = postprocess(mail(), raw("Jobs / Hiring", jobs=[{"title": "T", "link": "https://a.com/j", "company": "C", "summary": "S"}]), s, TODAY)
    x = c.to_legacy()
    assert x.category.value == "Jobs / Hiring" and x.jobs[0].company == "C"


# ---------------------------------------------------------------- threads
def test_thread_grouping_shows_latest_with_highest_urgency():
    def row(mid, tid, ts, urg):
        return {"message_id": mid, "thread_id": tid, "internal_ts": ts, "urgency": urg}
    g = group_threads([row("a1", "A", 1, "urgent"), row("a2", "A", 5, "normal"),   # reply is calmer, thread stays urgent
                       row("b1", "B", 9, "noise"), row("c1", "C", 7, "normal")])
    assert [x.thread_id for x in g] == ["A", "C", "B"]
    a = g[0]
    assert a.latest["message_id"] == "a2" and a.urgency == "urgent" and a.count == 2 and a.message_ids == ["a1", "a2"]


# ---------------------------------------------------------------- prompt + Gemini call path
def test_system_prompt_is_built_from_config(s):
    sys = build_system(s)
    for name in s.categories:
        assert name in sys
    assert "UNTRUSTED" in sys and "urgent" in sys and "security" in sys and "English" in sys


def test_prompt_masks_codes_in_body():
    assert "123456" not in build_prompt(mail(body="your verification code is 123456 ok"))


class FakeGenai:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), 0
        self.models = self

    def generate_content(self, model, contents, config):
        self.calls += 1
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return type("R", (), {"text": json.dumps(r)})()


def test_classifier_validates_retries_and_postprocesses(s, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    s.min_seconds_between_llm_calls = 0
    good = {"category": "Invoices / Billing", "urgency": "normal", "summary": "Bill",
            "due_date": "2999-01-01", "amount": 12.5, "tags": ["billing"]}
    fake = FakeGenai([RuntimeError("429"), {"category": "Hax", "urgency": "normal", "summary": "s"}, good])
    c = Classifier(s, client=fake).classify(mail("Invoice"))
    assert fake.calls == 3                                   # transient error + schema violation both retried
    assert (c.category, c.urgency, c.fields["amount"], c.tags) == ("Invoices / Billing", "normal", 12.5, ["billing"])

    fake = FakeGenai([RuntimeError("down")] * 3)
    with pytest.raises(RuntimeError, match="failed after 3"):
        Classifier(s, client=fake).classify(mail())


# ---------------------------------------------------------------- pipeline persists to SQLite
class OneMailGmail:
    creds = None

    def __init__(self, emails):
        self.emails = {e.message_id: e for e in emails}
        self.modified = []

    def list_ids(self, q):
        return list(self.emails)

    def get_email(self, mid, n=8000):
        return self.emails[mid]

    def modify(self, ids, add, remove):
        self.modified.append((ids, add, remove))


def test_pipeline_stores_v2_rows_only_when_not_dry_run(s, tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    s.min_seconds_between_llm_calls = 0
    reply = {"category": "Work / Action required", "urgency": "normal", "summary": "Review", "tags": [],
             "action_items": ["Review doc"], "deadline": "2026-12-17"}
    g = OneMailGmail([mail("Please review", mid="m9", tid="t9", ts=2000)])

    st = State(tmp_path / "a.db")
    pipeline.run(s, g, Classifier(s, client=FakeGenai([reply])), st, dry_run=True, out_dir=tmp_path)
    assert st.get_message("m9") is None                      # dry-run persists nothing

    st = State(tmp_path / "b.db")
    res = pipeline.run(s, g, Classifier(s, client=FakeGenai([reply])), st, out_dir=tmp_path)
    row = st.get_message("m9")
    assert row["category"] == "Work / Action required" and row["run_id"] == res.run_id
    assert row["fields"]["action_items"] == ["Review doc"] and row["permalink"].endswith("t9")
    assert "body" not in row   # email bodies are never stored
