import sqlite3

import pytest

from gmail_digest.config import ConfigError, load_settings
from gmail_digest.labels import normalize_label
from gmail_digest.schema_builder import build_extraction_model
from gmail_digest.state import State


def write_cfg(tmp_path, body: str):
    p = tmp_path / "c.toml"
    p.write_text(body, encoding="utf-8")
    return p


BASE = """
[actions.urgent]
add_labels = ["STARRED"]
[actions.normal]
[actions.noise]
remove_labels = ["UNREAD", "INBOX"]
[tags]
job = "jobs"
[categories.A]
label = "Work"
[[categories.A.fields]]
name = "deadline"
type = "date"
[categories.B]
label = "Jobs"
[[categories.B.fields]]
name = "jobs"
type = "table"
[[categories.B.fields.columns]]
name = "title"
type = "text"
[[categories.B.fields.columns]]
name = "link"
type = "url"
[[categories.B.fields.columns]]
name = "summary"
type = "text"
"""


def test_real_config_loads_and_builds_schema():
    s = load_settings()
    assert set(s.actions) == {"urgent", "normal", "noise"}
    M = build_extraction_model(s)
    assert {"category", "urgency", "summary", "tags", "jobs", "amount", "deadline"} <= set(M.model_fields)


def test_normalize_label_ignores_case_accents_spacing_not_translation():
    assert normalize_label("  Cong  Viec ") == normalize_label("Công việc") == "cong viec"
    assert normalize_label("AI / Work") == normalize_label("ai/work") == "ai/work"
    assert normalize_label("Đơn hàng") == "don hang"
    assert normalize_label("Work") != normalize_label("Công việc")


def test_config_errors_are_clear(tmp_path):
    ok = write_cfg(tmp_path, BASE)
    assert load_settings(ok).categories["A"].label == "Work"

    def bad(old, new, expect):
        p = write_cfg(tmp_path, BASE.replace(old, new, 1))
        with pytest.raises(ConfigError, match=expect):
            load_settings(p)

    bad('type = "date"', 'type = "datetime"', "not allowed")
    bad('name = "deadline"', 'name = "Deadline"', "lowercase")
    bad('name = "deadline"', 'name = "summary"', "built-in")
    bad('label = "Jobs"', 'label = "work"', "collides")          # normalized duplicate label
    bad('[actions.noise]\nremove_labels = ["UNREAD", "INBOX"]', '[actions.noise]\nremove_labels = ["TRASH"]', "not allowed")
    bad('[actions.normal]\n', '', "exactly")
    bad('name = "title"\ntype = "text"', 'name = "title"\ntype = "table"', "not allowed")


def test_field_type_conflict_across_categories(tmp_path):
    body = BASE + '\n[[categories.B.fields]]\nname = "deadline"\ntype = "text"\n'
    with pytest.raises(ConfigError, match="different types"):
        load_settings(write_cfg(tmp_path, body))


def test_rule_validation(tmp_path):
    def rule(extra):
        return write_cfg(tmp_path, BASE + "\n[[rules]]\nfield = 'subject'\npattern = 'x'\n" + extra)
    load_settings(rule("urgency = 'noise'"))
    for extra, msg in [("category = 'Nope'", "unknown category"), ("urgency = 'huge'", "urgency"),
                       ("add_tags = ['zzz']", "unknown tags"), ("", "at least one")]:
        with pytest.raises(ConfigError, match=msg):
            load_settings(rule(extra))
    with pytest.raises(ConfigError, match="bad regex"):
        load_settings(write_cfg(tmp_path, BASE + "\n[[rules]]\nfield='sender'\npattern='('\ncategory='A'\n"))


def test_dynamic_schema_validates_and_sanitizes(tmp_path):
    M = build_extraction_model(load_settings(write_cfg(tmp_path, BASE)))
    x = M.model_validate({
        "category": "B", "urgency": "normal", "summary": "Enter code 123456 now", "tags": ["job"],
        "jobs": [{"title": "AI Eng", "link": "https://www.linkedin.com/comm/jobs/view/42/?trackingId=z",
                  "summary": "pin 998877"}, {"title": "Bad", "link": "javascript:alert(1)"}]})
    assert "123456" not in x.summary
    assert x.jobs[0].link == "https://www.linkedin.com/jobs/view/42/" and x.jobs[1].link is None
    assert "998877" not in x.jobs[0].summary
    for bad in ({"category": "Hax", "urgency": "normal", "summary": "s"},
                {"category": "A", "urgency": "huge", "summary": "s"},
                {"category": "A", "urgency": "normal", "summary": "s", "tags": ["nope"]}):
        with pytest.raises(Exception):
            M.model_validate(bad)
    # json schema is what Gemini receives: enums, nested rows, no config-invented types
    sch = M.model_json_schema()
    assert sch["properties"]["urgency"]["$ref"] or sch["properties"]["urgency"].get("enum")


def test_omitted_fields_get_proper_defaults(tmp_path):
    import warnings
    body = BASE + '\n[[categories.A.fields]]\nname = "items"\ntype = "list"\n'
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # no pydantic schema warnings
        M = build_extraction_model(load_settings(write_cfg(tmp_path, body)))
        M.model_json_schema()
    x = M.model_validate({"category": "A", "urgency": "normal", "summary": "s"})
    assert x.items == [] and x.deadline is None and x.jobs == [] and x.tags == []


def test_no_tags_config_omits_tags_field(tmp_path):
    M = build_extraction_model(load_settings(write_cfg(tmp_path, BASE.replace('[tags]\njob = "jobs"\n', ""))))
    assert "tags" not in M.model_fields


# ---------------------------------------------------------------- state / migration
def test_v1_database_upgrades_in_place(tmp_path):
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.executescript("""
      CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT);
      CREATE TABLE processed (message_id TEXT PRIMARY KEY, run_id TEXT, ts INTEGER);
      CREATE TABLE runs (run_id TEXT PRIMARY KEY, started INTEGER, finished INTEGER, status TEXT,
                         n_ok INTEGER, n_failed INTEGER, note TEXT);
      INSERT INTO kv VALUES ('watermark','123'); INSERT INTO processed VALUES ('m1','r1',1);
      INSERT INTO runs VALUES ('r1',1,2,'ok',3,0,'');""")
    c.commit(); c.close()
    st = State(db)
    assert st.get_watermark() == 123 and st.is_processed("m1")
    cols = {r[1] for r in st.db.execute("PRAGMA table_info(runs)")}
    assert {"mode", "after_ts", "before_ts", "n_applied"} <= cols
    State(db)  # second open is a no-op
    assert st.db.execute("SELECT v FROM kv WHERE k='schema_version'").fetchone()[0] == "2"


def test_message_upsert_is_idempotent_and_roundtrips(tmp_path):
    st = State(tmp_path / "s.db")
    m = dict(message_id="m1", thread_id="t1", internal_ts=100, sender="a@x", subject="Hi Đà",
             category="A", urgency="urgent", tags=["job"], summary="s", fields={"deadline": "2026-12-20", "jobs": [{"title": "T"}]},
             permalink="https://mail.google.com/x", run_id="r1", model="m", rules=["rule0"])
    st.upsert_message(m); st.upsert_message({**m, "urgency": "noise", "run_id": "r2"})
    rows = st.messages_since(0)
    assert len(rows) == 1 and rows[0]["urgency"] == "noise" and rows[0]["fields"]["jobs"][0]["title"] == "T"
    assert rows[0]["tags"] == ["job"] and rows[0]["subject"] == "Hi Đà"
    assert st.messages_for_run("r1") == [] and len(st.messages_for_run("r2")) == 1


def test_mutations_roundtrip_and_undo_marking(tmp_path):
    st = State(tmp_path / "s.db")
    st.record_mutation("r1", "m1", ["INBOX", "UNREAD"], ["AI/Work"])
    st.record_mutation("r1", "m2", ["INBOX"], ["AI/Work", "STARRED"])
    act = st.active_mutations("r1")
    assert [a["message_id"] for a in act] == ["m1", "m2"] and act[0]["before"] == ["INBOX", "UNREAD"]
    st.mark_undone([act[0]["id"]])
    assert [a["message_id"] for a in st.active_mutations("r1")] == ["m2"]


def test_telegram_outbox_retry_semantics(tmp_path):
    st = State(tmp_path / "s.db")
    i = st.enqueue_telegram("r1", "digest", "hello")
    assert [p["id"] for p in st.pending_telegram()] == [i]
    st.mark_telegram(i, ok=False, error="timeout")
    assert st.pending_telegram()[0]["attempts"] == 1
    for _ in range(4):
        st.mark_telegram(i, ok=False, error="timeout")
    assert st.pending_telegram(max_attempts=5) == []     # gives up after 5 failures
    j = st.enqueue_telegram("r1", "alert", "x"); st.mark_telegram(j, ok=True)
    assert st.pending_telegram() == []
