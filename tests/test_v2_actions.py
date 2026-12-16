import json
import time

import pytest

from gmail_digest import actions, pipeline
from gmail_digest.classification import Classified, postprocess
from gmail_digest.classifier import Classifier
from gmail_digest.config import ConfigError, load_settings
from gmail_digest.labels import LabelResolver
from gmail_digest.models import Email, Record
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


def email(mid="m1", subject="s", sender="a@x.com", tid=None, labels=("INBOX", "UNREAD")):
    return Email(message_id=mid, thread_id=tid or "t" + mid, date="d", internal_ts=1000, sender=sender,
                 subject=subject, body="b", label_ids=list(labels))


def rec(s, mid="m1", category="Personal / Other", urgency="normal", sender="a@x.com", labels=("INBOX", "UNREAD"), **f):
    e = email(mid, sender=sender, labels=labels)
    c = Classified(category=category, urgency=urgency, summary="s", fields=f)
    return Record(email=e, extraction=c.to_legacy(), classified=c.to_row(e, "", "m"))


def plan_for(s, recs, user_labels=()):
    return actions.build_plan(recs, s, LabelResolver([*FakeMailbox().list_labels(), *user_labels], s))


def U(lid, name):
    return {"id": lid, "name": name, "type": "user"}


# ------------------------------------------------------------------ label resolver
def test_resolver_reuses_existing_labels_before_creating(s):
    s.categories["Work / Action required"].aliases = ["Công việc"]
    labels = FakeMailbox(user_labels=[U("Label_1", "CÔNG VIỆC"), U("Label_2", "invoices"), U("Label_3", "AI/Jobs")]).list_labels()
    r = LabelResolver(labels, s).resolve_all()
    assert (r["Work / Action required"].name, r["Work / Action required"].via, r["Work / Action required"].id) == ("CÔNG VIỆC", "alias", "Label_1")
    assert (r["Invoices / Billing"].name, r["Invoices / Billing"].via) == ("invoices", "label")      # case-insensitive
    assert (r["Jobs / Hiring"].name, r["Jobs / Hiring"].via) == ("AI/Jobs", "ai-prefixed")
    new = r["Personal / Other"]
    assert (new.name, new.exists, new.id, new.via) == ("AI/Other", False, None, "new")              # created ONLY under AI/


def test_resolver_does_not_translate_or_match_system_labels(s):
    r = LabelResolver(FakeMailbox(user_labels=[U("Label_1", "Công việc")]).list_labels(), s).resolve("Work / Action required")
    assert r.via == "new"                                    # no alias configured -> no match, no translation
    s.categories["Personal / Other"].aliases = ["STARRED", "inbox"]
    assert LabelResolver(FakeMailbox().list_labels(), s).resolve("Personal / Other").via == "new"


def test_resolver_warns_on_ambiguous_labels(s):
    lr = LabelResolver(FakeMailbox(user_labels=[U("Label_1", "work"), U("Label_2", "Work")]).list_labels(), s)
    assert lr.resolve("Work / Action required").id == "Label_2" and lr.warnings   # exact spelling wins


def test_config_rejects_builtin_label_names(tmp_path):
    base = (tmp_path / "c.toml")
    base.write_text('[actions.urgent]\n[actions.normal]\n[actions.noise]\n[categories.A]\nlabel = "Inbox"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="built-in"):
        load_settings(base)


# ------------------------------------------------------------------ safety rules
def ops(s, category, urgency, before=("INBOX", "UNREAD"), sender="a@x.com"):
    a = s.actions[urgency]
    item = {"category": category, "urgency": urgency, "sender": sender, "add": a.add_labels, "remove": a.remove_labels}
    return actions.effective_ops(item, list(before), s, "Label_9")


def test_noise_is_labeled_read_and_archived(s):
    add, rem, notes = ops(s, "Notifications / Newsletters", "noise")
    assert add == ["Label_9"] and set(rem) == {"UNREAD", "INBOX"} and notes == []


def test_normal_gets_label_only_and_urgent_gets_star_and_stays_visible(s):
    assert ops(s, "Personal / Other", "normal") == (["Label_9"], [], [])
    add, rem, _ = ops(s, "Work / Action required", "urgent")
    assert set(add) == {"STARRED", "IMPORTANT", "Label_9"} and rem == []


@pytest.mark.parametrize("category,before,sender,why", [
    ("Work / Action required", ("INBOX", "UNREAD"), "a@x.com", "never-archive category"),
    ("Invoices / Billing", ("INBOX", "UNREAD"), "a@x.com", "never-archive category"),
    ("Notifications / Newsletters", ("INBOX", "UNREAD", "STARRED"), "a@x.com", "starred"),
    ("Notifications / Newsletters", ("INBOX", "UNREAD"), "boss@corp.com", "allowlisted sender"),
])
def test_inbox_is_never_removed_when_a_hard_rule_applies(s, category, before, sender, why):
    s.allowlist_senders = ["corp.com"]
    add, rem, notes = ops(s, category, "noise", before, sender)
    assert "INBOX" not in rem and any(why in n for n in notes)
    assert "UNREAD" in rem       # marking read is still allowed; only hiding is blocked


def test_urgent_never_loses_inbox_or_unread_even_if_config_says_so(s):
    s.actions["urgent"].remove_labels = ["UNREAD", "INBOX"]
    _, rem, notes = ops(s, "Personal / Other", "urgent")
    assert rem == [] and any("urgent" in n for n in notes)


def test_noop_changes_are_filtered_out(s):
    add, rem, _ = ops(s, "Notifications / Newsletters", "noise", before=("Label_9",))
    assert add == [] and rem == []                          # already labeled, already read, already archived


# ------------------------------------------------------------------ plan
def test_plan_is_json_serializable_and_describes_itself(s):
    recs = [rec(s, "m1", "Work / Action required", "urgent"), rec(s, "m2", "Notifications / Newsletters", "noise")]
    plan = plan_for(s, recs, [U("Label_1", "Work")])
    json.dumps(plan)
    text = "\n".join(actions.describe_plan(plan))
    assert "reuse existing" in text and "will CREATE" in text and "AI/Newsletters" in text
    assert "starred 1" in text and "archived 1" in text and "marked read 1" in text


def test_jobs_floor_keeps_job_alerts_out_of_the_archive(s):
    c = postprocess(email(sender="jobalerts@linkedin.com"),
                    {"category": "Jobs / Hiring", "urgency": "noise", "tags": [], "summary": "s",
                     "jobs": [{"title": "T", "link": "https://www.linkedin.com/jobs/view/1/"}]}, s)
    assert c.urgency == "normal" and any("floor" in a for a in c.rules)
    assert ops(s, "Jobs / Hiring", c.urgency)[1] == []


# ------------------------------------------------------------------ apply
def test_apply_creates_label_once_records_before_after_and_uses_fresh_labels(s, st):
    mb = FakeMailbox([email("m1"), email("m2"), email("m3")], user_labels=[U("Label_1", "Work")])
    recs = [rec(s, "m1", "Notifications / Newsletters", "noise"), rec(s, "m2", "Notifications / Newsletters", "noise"),
            rec(s, "m3", "Work / Action required", "urgent")]
    plan = plan_for(s, recs, mb.user_labels)
    mb.msg_labels["m2"].append("STARRED")                    # user stars m2 AFTER the plan was made
    stats = actions.apply_plan(plan, mb, st, s, "run1", "test")

    assert mb.created == ["AI/Newsletters"] and stats["created_labels"] == ["AI/Newsletters"]
    assert "INBOX" not in mb.msg_labels["m1"] and "UNREAD" not in mb.msg_labels["m1"]       # archived + read
    assert "INBOX" in mb.msg_labels["m2"]                                                    # fresh starred state respected
    assert {"STARRED", "IMPORTANT", "Label_1"} <= set(mb.msg_labels["m3"]) and "UNREAD" in mb.msg_labels["m3"]
    assert stats["applied"] == 3 and stats["archived"] == 1
    m1 = next(m for m in st.active_mutations("run1") if m["message_id"] == "m1")
    assert m1["before"] == ["INBOX", "UNREAD"] and "INBOX" not in m1["after"] and "Label_2" in m1["after"]


def test_apply_rerun_is_a_noop(s, st):
    mb = FakeMailbox([email("m1")])
    plan = plan_for(s, [rec(s, "m1", "Notifications / Newsletters", "noise")])
    actions.apply_plan(plan, mb, st, s, "r1", "t")
    calls = len(mb.modified)
    stats = actions.apply_plan(plan_for(s, [rec(s, "m1", "Notifications / Newsletters", "noise")], mb.user_labels), mb, st, s, "r2", "t")
    assert stats["applied"] == 0 and len(mb.modified) == calls


def test_trash_and_spam_can_never_be_touched(s, st):
    mb = FakeMailbox([email("m1")])
    plan = plan_for(s, [rec(s, "m1")])
    plan["items"][0]["add"] = ["TRASH"]
    with pytest.raises(ValueError, match="disallowed"):
        actions.apply_plan(plan, mb, st, s, "r", "t")
    with pytest.raises(ValueError, match="refusing"):
        mb.modify(["m1"], ["TRASH"], [])
    assert mb.modified == []


# ------------------------------------------------------------------ undo
def applied_run(s, st, mb, recs, run="r1"):
    actions.apply_plan(plan_for(s, recs, mb.user_labels), mb, st, s, run, "t")


def test_undo_restores_exactly_what_the_run_changed(s, st):
    mb = FakeMailbox([email("m1"), email("m2")])
    before = {m: sorted(v) for m, v in mb.msg_labels.items()}
    applied_run(s, st, mb, [rec(s, "m1", "Notifications / Newsletters", "noise"), rec(s, "m2", "Work / Action required", "urgent")])
    assert sorted(mb.msg_labels["m1"]) != before["m1"]

    n_calls = len(mb.modified)
    prev = actions.undo_run("r1", mb, st)                    # preview: no writes
    assert prev["to_restore"] == 2 and prev["restored"] == 0 and len(mb.modified) == n_calls

    out = actions.undo_run("r1", mb, st, execute=True)
    assert out["restored"] == 2
    assert {m: sorted(set(v) - {"Label_1", "Label_2"}) for m, v in mb.msg_labels.items()} == before
    assert "Label_1" not in mb.msg_labels["m1"] and "Label_2" not in mb.msg_labels["m2"]    # our labels removed
    assert actions.undo_run("r1", mb, st, execute=True)["restored"] == 0                    # idempotent


def test_undo_leaves_your_own_later_changes_alone(s, st):
    mb = FakeMailbox([email("m1")])
    applied_run(s, st, mb, [rec(s, "m1", "Notifications / Newsletters", "noise")])
    mb.msg_labels["m1"] += ["Label_77", "INBOX"]            # you moved it back to the inbox yourself and added a label
    actions.undo_run("r1", mb, st, execute=True)
    assert "Label_77" in mb.msg_labels["m1"]                 # untouched
    assert mb.msg_labels["m1"].count("INBOX") == 1           # not duplicated


def test_partial_failure_is_still_undoable(s, st):
    mb = FakeMailbox([email("m1"), email("m2")])
    real = mb.modify
    calls = {"n": 0}

    def flaky(ids, add, rem):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("network down")
        real(ids, add, rem)
    mb.modify = flaky
    plan = plan_for(s, [rec(s, "m1", "Notifications / Newsletters", "noise"), rec(s, "m2", "Work / Action required", "urgent")])
    with pytest.raises(RuntimeError):
        actions.apply_plan(plan, mb, st, s, "r1", "t")
    assert len(st.active_mutations("r1")) == 1               # the successful group was recorded
    mb.modify = real
    assert actions.undo_run("r1", mb, st, execute=True)["restored"] == 1


# ------------------------------------------------------------------ MCP stored-plan guardrails
def stored(s, st, n=1, **over):
    items = [rec(s, f"m{i}", "Personal / Other") for i in range(n)]
    plan = plan_for(s, items)
    return st.save_plan({**plan, **over}), plan


def test_stored_plan_guardrails(s, st):
    mb = FakeMailbox([email(f"m{i}") for i in range(60)])
    with pytest.raises(ValueError, match="unknown"):
        actions.apply_stored_plan("nope", mb, st, s)
    big, _ = stored(s, st, n=s.max_apply_messages + 1)
    with pytest.raises(ValueError, match="cap"):
        actions.apply_stored_plan(big, mb, st, s)

    ok, _ = stored(s, st, n=2)
    assert actions.apply_stored_plan(ok, mb, st, s)["applied"] == 2
    with pytest.raises(ValueError, match="already"):
        actions.apply_stored_plan(ok, mb, st, s)

    old, _ = stored(s, st)
    st.db.execute("UPDATE plans SET created=? WHERE plan_id=?", (int(time.time()) - 10 * 3600, old))
    with pytest.raises(ValueError, match="expired"):
        actions.apply_stored_plan(old, mb, st, s)


def test_tampered_stored_plan_is_rejected(s, st):
    mb = FakeMailbox([email("m0")])
    _, plan = stored(s, st)
    bad = json.loads(json.dumps(plan))
    bad["labels"]["Personal / Other"]["name"] = "AI/Secrets"            # label config does not define
    with pytest.raises(ValueError, match="does not define"):
        actions.apply_stored_plan(st.save_plan(bad), mb, st, s)
    bad = json.loads(json.dumps(plan))
    bad["items"][0]["remove"] = ["INBOX", "SPAM"]
    with pytest.raises(ValueError, match="disallowed"):
        actions.apply_stored_plan(st.save_plan(bad), mb, st, s)
    assert mb.modified == [] and mb.created == []


# ------------------------------------------------------------------ pipeline integration
class Reply:
    def __init__(self, replies):
        self.replies, self.models = list(replies), self

    def generate_content(self, model, contents, config):
        return type("R", (), {"text": json.dumps(self.replies.pop(0))})()


def test_pipeline_dry_run_previews_and_apply_mutates_and_records(s, st, tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    s.min_seconds_between_llm_calls = 0
    reply = {"category": "Notifications / Newsletters", "urgency": "noise", "summary": "promo", "tags": []}

    mb = FakeMailbox([email("m1", sender="promo@shop.com")])
    res = pipeline.run(s, mb, Classifier(s, client=Reply([reply])), st, dry_run=True, apply=True, out_dir=tmp_path)
    assert mb.modified == [] and mb.created == [] and res.applied == 0           # --dry-run never writes, even with --apply
    md = res.md_path.read_text(encoding="utf-8")
    assert "Planned mailbox changes" in md and "will CREATE" in md and "archived 1" in md

    res = pipeline.run(s, mb, Classifier(s, client=Reply([reply])), st, apply=True, out_dir=tmp_path)
    assert res.applied == 1 and mb.created == ["AI/Newsletters"] and "INBOX" not in mb.msg_labels["m1"]
    assert len(st.active_mutations(res.run_id)) == 1
    assert st.db.execute("SELECT n_applied FROM runs WHERE run_id=?", (res.run_id,)).fetchone()[0] == 1

    out = actions.undo_run(res.run_id, mb, st, execute=True)
    assert out["restored"] == 1 and "INBOX" in mb.msg_labels["m1"] and "UNREAD" in mb.msg_labels["m1"]
