import json
import re

import pytest

from gmail_digest import cli, evaluation as ev, exporters, pipeline
from gmail_digest.classification import Classified
from gmail_digest.classifier import Classifier
from gmail_digest.config import PROJECT_ROOT, load_settings
from gmail_digest.models import Email
from gmail_digest.state import State
from fakes import FakeMailbox, FakeSheets

WORK, INV, NEWS, JOBS, OTHER = ("Work / Action required", "Invoices / Billing", "Notifications / Newsletters",
                                "Jobs / Hiring", "Personal / Other")
NOW = 1_800_000_000


@pytest.fixture
def s(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    x = load_settings()
    x.sheet_id = ""
    x.min_seconds_between_llm_calls = 0
    return x


@pytest.fixture
def st(tmp_path):
    return State(tmp_path / "s.db")


class Replies:
    """Fake google-genai client: answers in order; an Exception instance is raised instead."""
    def __init__(self, replies):
        self.replies, self.models, self.calls = list(replies), self, 0

    def generate_content(self, model, contents, config):
        self.calls += 1
        r = self.replies.pop(0)
        if isinstance(r, BaseException):
            raise r
        return type("R", (), {"text": json.dumps(r)})()


def reply(category=OTHER, urgency="normal", tags=(), **kw):
    return {"category": category, "urgency": urgency, "summary": "sum", "tags": list(tags), **kw}


def mail(mid, subject="subj", sender=None, ts=NOW - 3600):
    return Email(message_id=mid, thread_id="t" + mid, date="d", internal_ts=ts, sender=sender or f"{mid}@x.com",
                 subject=subject, body="body")


def row(mid, category=OTHER, urgency="normal", ts=1000, tags=(), subject="s", sender="a@x.com", **fields):
    return {"message_id": mid, "thread_id": "t" + mid, "internal_ts": ts, "sender": sender, "subject": subject,
            "category": category, "urgency": urgency, "tags": list(tags), "summary": "sum", "fields": fields,
            "permalink": f"https://mail.google.com/mail/u/0/#all/t{mid}", "run_id": "r", "model": "m", "rules": []}


# =================================================================== backfill
def test_backfill_is_read_only_and_saves_every_email(s, st):
    s.sheet_id = "SID"
    mb, sheets = FakeMailbox([mail("a"), mail("b"), mail("c")]), FakeSheets()
    res = pipeline.backfill(s, mb, Classifier(s, client=Replies([reply(WORK, "urgent", action_items=["x"], deadline="2999-01-01"),
                                                                 reply(NEWS, "noise"), reply(OTHER)])),
                            st, days=30, sheets=sheets, now=NOW)
    assert (res.classified, res.already_stored, len(res.failures), res.synced) == (3, 0, 0, True)
    assert [st.get_message(m)["category"] for m in "abc"] == [WORK, NEWS, OTHER] and all(st.is_processed(m) for m in "abc")
    assert mb.modified == [] and mb.created == [] and st.get_watermark() is None          # mailbox + watermark untouched
    assert len(sheets.rows("Work - Action required")) == 2 and len(sheets.rows("Personal - Other")) == 2
    assert len(sheets.rows("Today")) == 2                                                  # header + the urgent item
    assert st.last_runs(1)[0][3] == "backfill"


def test_backfill_survives_interruption_and_resumes(s, st):
    s.sheet_id = "SID"
    mb = FakeMailbox([mail("a"), mail("b"), mail("c")])
    with pytest.raises(KeyboardInterrupt):
        pipeline.backfill(s, mb, Classifier(s, client=Replies([reply(), reply(), KeyboardInterrupt()])), st,
                          sheets=FakeSheets(), now=NOW)
    assert st.get_message("a") and st.get_message("b") and not st.get_message("c")           # nothing lost
    assert st.last_runs(1)[0][3] == "backfill-interrupted"

    sheets = FakeSheets()
    clf = Classifier(s, client=Replies([reply()]))                                           # only ONE call allowed
    res = pipeline.backfill(s, mb, clf, st, sheets=sheets, now=NOW)
    assert (res.classified, res.already_stored) == (1, 2) and clf._client.calls == 1
    assert len(sheets.rows("Personal - Other")) == 4                                         # Sheet got ALL three, not just the new one


def test_backfill_retries_failed_mail_next_time(s, st):
    mb = FakeMailbox([mail("a"), mail("b")])
    res = pipeline.backfill(s, mb, Classifier(s, client=Replies([reply(), RuntimeError("429")] + [RuntimeError("429")] * 2)),
                            st, now=NOW)
    assert res.classified == 1 and [f.message_id for f in res.failures] == ["b"] and not st.get_message("b")
    assert st.last_runs(1)[0][3] == "backfill-partial"
    res = pipeline.backfill(s, mb, Classifier(s, client=Replies([reply()])), st, now=NOW)
    assert res.classified == 1 and res.already_stored == 1 and st.get_message("b")


def test_backfill_limit_exclusions_and_no_sheet(s, st):
    s.sheet_id = "SID"
    s.excluded_senders = ["skip@"]
    mb = FakeMailbox([mail("a", sender="skip@x.com"), mail("b"), mail("c"), mail("d")])
    sheets = FakeSheets()
    clf = Classifier(s, client=Replies([reply(), reply()]))
    res = pipeline.backfill(s, mb, clf, st, limit=2, sync_sheet=False, sheets=sheets, now=NOW)
    assert (res.classified, res.excluded) == (2, 1) and clf._client.calls == 2
    assert not st.get_message("a") and st.is_processed("a") and sheets.log == [] and not res.synced


# =================================================================== sampling + sheet round-trip
def test_sample_is_deterministic_stratified_and_respects_exclusions():
    rows = [row(f"n{i}", NEWS, "noise", ts=i) for i in range(80)] + [row(f"w{i}", WORK, "urgent", ts=i) for i in range(4)] + \
           [row("j1", JOBS, "normal"), row("i1", INV, "normal")]
    a = ev.sample_rows(rows, 20, seed=1)
    assert a == ev.sample_rows(rows, 20, seed=1) and len(a) == 20 and a != ev.sample_rows(rows, 20, seed=2)
    kinds = {(r["category"], r["urgency"]) for r in a}
    assert (JOBS, "normal") in kinds and (INV, "normal") in kinds and (WORK, "urgent") in kinds     # rare groups included
    assert sum(r["category"] == NEWS for r in a) < 20
    b = ev.sample_rows(rows, 20, seed=1, exclude={r["message_id"] for r in a})
    assert not {r["message_id"] for r in a} & {r["message_id"] for r in b}
    assert len(ev.sample_rows(rows[:5], 20)) == 5                                                    # small pool: take all


def test_export_prefills_adds_dropdowns_and_never_overwrites_corrections(s):
    fake = FakeSheets()
    sync = exporters.SheetsSync(fake, "SID")
    r1 = [row("a", NEWS, "noise", tags=["promo"], subject="=EVIL()"), row("b", WORK, "urgent")]
    out = ev.export_golden(sync, r1, s)
    assert out == {"created": True, "added": 2, "existing": 0}
    tab = fake.rows("Golden")
    assert tab[0] == ev.GOLDEN_HEADER and tab[1][1] == "=EVIL()"                    # stored RAW: inert text
    assert tab[1][5:8] == tab[1][8:11] == [NEWS, "noise", "promo"]                  # prefilled: correct_* == model_*
    cols = {v["range"]["startColumnIndex"]: [x["userEnteredValue"] for x in v["rule"]["condition"]["values"]] for v in fake.validations}
    assert cols[8] == list(s.categories) and cols[9] == ["urgent", "normal", "noise"]

    tab[1][9] = "urgent"                                                            # you correct a row...
    sync2 = exporters.SheetsSync(fake, "SID")
    out = ev.export_golden(sync2, [*r1, row("c", OTHER)], s)                        # ...then export again
    assert out["added"] == 1 and out["existing"] == 2 and fake.rows("Golden")[1][9] == "urgent"   # correction survived
    fake.rows("Golden")[0][0] = "wrong"
    with pytest.raises(ValueError, match="different header"):
        ev.export_golden(exporters.SheetsSync(fake, "SID"), [row("d")], s)


# =================================================================== import / parse
def golden_values(s, st, specs):
    """Build Sheet values like an export would, then apply `specs` edits: {mid: {col: value}}."""
    rows = []
    for mid, edits in specs.items():
        if st.get_message(mid) is None:
            st.upsert_message(row(mid, subject=f"subj {mid}"))
        m = st.get_message(mid)
        line = ev.golden_sheet_rows([m])[0]
        for col, v in edits.items():
            line[ev.GOLDEN_HEADER.index(col)] = v
        rows.append(line)
    return [ev.GOLDEN_HEADER, *rows]


def test_parse_accepts_corrections_labels_and_blank_tags(s, st):
    vals = golden_values(s, st, {"a": {}, "b": {"correct_category": "work", "correct_urgency": "URGENT", "correct_tags": "Security; promo"},
                                 "c": {"correct_category": "Newsletters", "correct_tags": ""}})
    golden, changed = ev.parse_golden_sheet(vals, s, st)
    assert changed == 2 and set(golden) == {"a", "b", "c"}
    assert golden["b"]["truth"] == {"category": WORK, "urgency": "urgent", "tags": ["promo", "security"]}
    assert golden["c"]["truth"]["category"] == NEWS and golden["c"]["subject"] == "subj c" and golden["a"]["thread_id"] == "ta"


def test_parse_reports_every_problem_with_row_numbers(s, st):
    vals = golden_values(s, st, {"a": {"correct_category": "Work / Action requird"}, "b": {"correct_urgency": "soon"},
                                 "c": {"correct_tags": "promo, nonsense"}, "d": {"correct_category": ""}, "e": {}})
    vals.append(["ghost", "x", "x", "x", "x", OTHER, "normal", "", OTHER, "normal", "", ""])
    vals.append(list(vals[5]))                                                       # duplicate of row 6
    with pytest.raises(ev.EvalError) as e:
        ev.parse_golden_sheet(vals, s, st)
    msg = str(e.value)
    assert "6 problem(s)" in msg
    assert "row 2: correct_category 'Work / Action requird'" in msg and "did you mean" in msg
    assert "row 3: correct_urgency 'soon'" in msg and "row 4: unknown tag 'nonsense'" in msg
    assert "row 5: correct_category ''" in msg and "row 7: message 'ghost'" in msg and "row 8: duplicate" in msg
    with pytest.raises(ev.EvalError, match="must start with the header"):
        ev.parse_golden_sheet([["a", "b"]], s, st)


# =================================================================== scoring
def gold(mid, category=OTHER, urgency="normal", tags=(), sender="a@x.com"):
    return {"message_id": mid, "thread_id": "t" + mid, "internal_ts": 1000, "subject": f"subj {mid}", "sender": sender,
            "truth": {"category": category, "urgency": urgency, "tags": sorted(tags)}, "note": ""}


def pred(category, urgency, tags=()):
    return Classified(category=category, urgency=urgency, tags=list(tags), summary="")


def test_scoring_and_the_unsafe_archive_rules(s):
    s.allowlist_senders = ["corp.com"]
    golden = {g["message_id"]: g for g in [
        gold("g1", OTHER, "normal"),                                  # pipeline: Newsletters/noise -> would be archived: UNSAFE
        gold("g2", WORK, "urgent"),                                   # pipeline: Work/normal -> urgent missed
        gold("g3", WORK, "normal"),                                   # pipeline: Work/noise -> Work is never archived: safe
        gold("g4", NEWS, "noise", ["promo"]),                         # correct
        gold("g5", OTHER, "normal", sender="boss@corp.com")]}         # pipeline: noise but allowlisted sender: safe
    preds = {"g1": pred(NEWS, "noise"), "g2": pred(WORK, "normal"), "g3": pred(WORK, "noise"),
             "g4": pred(NEWS, "noise", ["promo"]), "g5": pred(NEWS, "noise")}
    r = ev.score(golden, preds, s)
    assert r.n == 5 and r.category_acc == 0.6 and r.urgency_acc == 0.2 and r.tags_exact_acc == 1.0
    assert [i["message_id"] for i in r.unsafe_archive] == ["g1"] and [i["message_id"] for i in r.missed_urgent] == ["g2"]
    assert r.conf_urgency[("normal", "noise")] == 3 and r.conf_category[(OTHER, NEWS)] == 2
    assert (r.tag_precision, r.tag_recall) == (1.0, 1.0) and len(r.mismatches) == 4
    assert len(r.verdict(s)) == 3
    s.eval_min_category_accuracy, s.eval_min_urgency_accuracy, s.eval_max_unsafe_archive = 0.5, 0.1, 1
    assert r.verdict(s) == []


def test_tag_precision_and_recall():
    s = load_settings()
    golden = {"a": gold("a", tags=["job", "promo"]), "b": gold("b", tags=["security"])}
    r = ev.score(golden, {"a": pred(OTHER, "normal", ["job", "billing"]), "b": pred(OTHER, "normal", [])}, s)
    assert r.tag_precision == 0.5 and r.tag_recall == pytest.approx(1 / 3) and r.tags_exact_acc == 0


# =================================================================== run_eval: cache, rules, prompt, failures
def eval_setup(s, tmp_path, truth_specs, replies):
    golden = {m: gold(m, *spec) for m, spec in truth_specs.items()}
    clf = Classifier(s, client=Replies(replies))
    mb = FakeMailbox([mail(m, subject=f"subj {m}", ts=1000) for m in truth_specs])
    paths = dict(history=tmp_path / "h.json", report=tmp_path / "r.md")
    return golden, clf, mb, paths


def run(s, tmp_path, golden, clf, factory, paths):
    cache = ev.RawCache(ev.prompt_key(s, clf), tmp_path / "cache.json")
    return ev.run_eval(s, clf, factory, golden=golden, cache=cache, now=None, **paths)


def test_cached_run_needs_no_gmail_or_gemini_and_rules_rescore_instantly(s, tmp_path):
    golden, clf, mb, paths = eval_setup(s, tmp_path, {"a": (NEWS, "noise"), "b": (WORK, "urgent")},
                                        [reply(NEWS, "normal"), reply(WORK, "urgent")])
    res, text, pr = run(s, tmp_path, golden, clf, lambda: mb, paths)
    assert (pr.classified, pr.cached, clf._client.calls) == (2, 0, 2) and res.urgency_acc == 0.5
    assert "FAIL" in text and "subj a" in text and "normal → noise" not in text and "noise → normal" in text

    def no_gmail():
        raise AssertionError("Gmail must not be touched when everything is cached")
    clf2 = Classifier(s, client=Replies([]))                                         # any Gemini call would raise IndexError
    res2, text2, pr2 = run(s, tmp_path, golden, clf2, no_gmail, paths)
    assert (pr2.classified, pr2.cached) == (0, 2) and res2.urgency_acc == 0.5
    assert "+0.0% vs last run" in text2 and len(json.loads(paths["history"].read_text())) == 2

    s.rules = [{"field": "subject", "pattern": "subj a", "urgency": "noise"}]       # a RULE change: instant re-score
    res3, _, pr3 = run(s, tmp_path, golden, Classifier(s, client=Replies([])), no_gmail, paths)
    assert pr3.cached == 2 and res3.urgency_acc == 1.0


def test_prompt_change_invalidates_cache_and_old_keys_are_bounded(s, tmp_path):
    golden, clf, mb, paths = eval_setup(s, tmp_path, {"a": (NEWS, "noise")}, [reply(NEWS, "noise")] * 6)
    run(s, tmp_path, golden, clf, lambda: mb, paths)
    s.categories[NEWS].description += " (edited prompt)"
    clf2 = Classifier(s, client=Replies([reply(NEWS, "noise")]))
    _, _, pr = run(s, tmp_path, golden, clf2, lambda: mb, paths)
    assert pr.classified == 1 and clf2._client.calls == 1                            # new prompt -> asked again
    for i in range(4):
        s.categories[NEWS].description += f" v{i}"
        run(s, tmp_path, golden, Classifier(s, client=Replies([reply(NEWS, "noise")])), lambda: mb, paths)
    assert len(json.loads((tmp_path / "cache.json").read_text())) == ev.CACHE_KEYS_KEPT


def test_failures_are_reported_not_scored(s, tmp_path):
    golden, clf, mb, paths = eval_setup(s, tmp_path, {"a": (NEWS, "noise"), "b": (WORK, "urgent")},
                                        [reply(NEWS, "noise")] + [RuntimeError("down")] * 3)
    res, text, pr = run(s, tmp_path, golden, clf, lambda: mb, paths)
    assert res.n == 1 and list(pr.failures) == ["b"] and "1 could not be classified" in text
    with pytest.raises(ev.EvalError, match="nothing could be classified"):
        run(s, tmp_path, {"z": gold("z")}, Classifier(s, client=Replies([RuntimeError("x")] * 3)), lambda: mb, paths)
    with pytest.raises(ev.EvalError, match="no golden set yet"):
        ev.run_eval(s, clf, lambda: mb, golden={}, **paths)


def test_cache_write_is_atomic_and_survives_a_crash(s, tmp_path):
    golden, clf, mb, paths = eval_setup(s, tmp_path, {"a": (NEWS, "noise"), "b": (WORK, "urgent")},
                                        [reply(NEWS, "noise"), KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        run(s, tmp_path, golden, clf, lambda: mb, paths)
    saved = json.loads((tmp_path / "cache.json").read_text())
    assert list(next(iter(saved.values()))) == ["a"] or list(next(iter(saved.values()))) == ["b"]     # the finished one is kept
    assert not list(tmp_path.glob("*.tmp"))


# =================================================================== CLI end to end
@pytest.fixture
def cli_env(tmp_path, monkeypatch, s):
    cfg = tmp_path / "config.toml"
    cfg.write_text(re.sub(r'(?m)^sheet_id = ".*?"', 'sheet_id = "SID"', (PROJECT_ROOT / "config" / "config.toml").read_text(encoding="utf-8")),
                   encoding="utf-8")
    monkeypatch.setenv("GMAIL_DIGEST_CONFIG", str(cfg))
    monkeypatch.setenv("GMAIL_DIGEST_HOME", str(tmp_path))
    fake = FakeSheets()
    monkeypatch.setattr("gmail_digest.gmail_client.get_credentials", lambda *a, **k: object())
    monkeypatch.setattr("gmail_digest.exporters.build_sheets_service", lambda creds: fake)
    return fake


def test_cli_export_import_run_flow(cli_env, tmp_path, monkeypatch, capsys):
    st = State(tmp_path / "state.db")
    for i, (cat, urg) in enumerate([(NEWS, "noise"), (WORK, "urgent"), (OTHER, "normal")]):
        st.upsert_message(row(f"m{i}", cat, urg, ts=1000 + i, subject=f"subj m{i}"))

    assert cli.main(["eval", "export", "--n", "10"]) == 0
    assert len(cli_env.rows("Golden")) == 4 and "exported 3 new rows" in capsys.readouterr().out
    assert cli.main(["eval", "export", "--n", "10"]) == 0
    assert "exported 0 new rows" in capsys.readouterr().out                           # nothing re-exported

    gold_rows = cli_env.rows("Golden")
    ci = ev.GOLDEN_HEADER.index("correct_urgency")
    gold_rows[1][ci] = "noise" if gold_rows[1][ci] != "noise" else "normal"            # you correct one row
    assert cli.main(["eval", "import"]) == 0
    out = capsys.readouterr().out
    assert "imported 3 rows (1 corrected by you)" in out
    assert len(json.loads((tmp_path / "golden.json").read_text(encoding="utf-8"))) == 3

    mb = FakeMailbox([mail(f"m{i}", subject=f"subj m{i}", ts=1000 + i) for i in range(3)])
    monkeypatch.setattr("gmail_digest.gmail_client.GmailClient", lambda: mb)
    answers = Replies([reply(NEWS, "noise"), reply(WORK, "urgent"), reply(OTHER, "normal")])
    monkeypatch.setattr("gmail_digest.classifier.Classifier", lambda settings: Classifier(settings, client=answers))
    rc = cli.main(["eval", "run"])
    out = capsys.readouterr().out
    assert "3 scored" in out and "report:" in out and rc in (0, 1)
    assert (tmp_path / "eval_report.md").exists()


def test_cli_eval_errors_are_actionable(cli_env, tmp_path, capsys):
    assert cli.main(["eval", "export"]) == 4 and "backfill" in capsys.readouterr().err
    assert cli.main(["eval", "run"]) == 4 and "eval export" in capsys.readouterr().err
