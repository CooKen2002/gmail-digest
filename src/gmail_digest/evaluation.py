"""Golden-set evaluation: export a sample of classified mail for you to correct, import the corrections,
and score the current prompt / model / rules against them.

Privacy: the golden file, the raw-answer cache and the reports contain subjects, senders and summaries of
your mail. They live in the app data folder (%APPDATA%\\gmail-digest), never in the repository.

Fast iteration: raw model answers are cached per (model + prompt + schema). Changing rules, thresholds or
the action policy re-scores instantly with zero Gemini calls; changing the prompt, model or schema
invalidates the cache and re-classifies."""
from __future__ import annotations

import difflib
import hashlib
import json
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .classification import Classified, postprocess
from .classifier import Classifier
from .config import URGENCY_LEVELS, Settings, data_dir
from .labels import normalize_label
from .models import Email
from .state import State

GOLDEN_TAB = "Golden"
GOLDEN_HEADER = ["message_id", "subject", "sender", "summary", "open", "model_category", "model_urgency",
                 "model_tags", "correct_category", "correct_urgency", "correct_tags", "note"]
CACHE_KEYS_KEPT = 3


class EvalError(ValueError):
    """Bad golden data or eval setup; the message says exactly what to fix."""


# ------------------------------------------------------------------------------------------ storage
def golden_path() -> Path:
    return data_dir() / "golden.json"


def cache_path() -> Path:
    return data_dir() / "eval_cache.json"


def history_path() -> Path:
    return data_dir() / "eval_history.json"


def report_path() -> Path:
    return data_dir() / "eval_report.md"


def _load(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def _save(path: Path, obj) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)  # atomic: an interrupted write never corrupts the file


def load_golden(path: Path | None = None) -> dict[str, dict]:
    return _load(path or golden_path(), {})


def save_golden(golden: dict[str, dict], path: Path | None = None) -> None:
    _save(path or golden_path(), golden)


# ------------------------------------------------------------------------------------------ export
def sample_rows(rows: list[dict], n: int, seed: int = 1, exclude: set[str] = frozenset()) -> list[dict]:
    """Deterministic stratified sample: every (category, urgency) group is represented (up to 3 rows) so rare
    cases get tested, the rest is proportional. Rows already in the golden set are excluded."""
    pool = [r for r in rows if r["message_id"] not in exclude]
    if len(pool) <= n:
        return sorted(pool, key=lambda r: -r["internal_ts"])
    rng = random.Random(seed)
    groups: dict[tuple, list[dict]] = {}
    for r in sorted(pool, key=lambda r: r["message_id"]):
        groups.setdefault((r["category"], r["urgency"]), []).append(r)
    for g in groups.values():
        rng.shuffle(g)
    quota = {k: min(len(g), max(3, round(n * len(g) / len(pool)))) for k, g in groups.items()}
    while sum(quota.values()) > n:
        k = max(quota, key=lambda k: (quota[k], k))
        quota[k] -= 1
    while sum(quota.values()) < n:
        room = [k for k in quota if len(groups[k]) > quota[k]]
        if not room:
            break
        quota[max(room, key=lambda k: (len(groups[k]) - quota[k], k))] += 1
    chosen = [r for k in sorted(groups) for r in groups[k][:quota[k]]]
    return sorted(chosen, key=lambda r: -r["internal_ts"])


def golden_sheet_rows(rows: list[dict]) -> list[list]:
    """Pre-filled so you only edit what is wrong. Written RAW (no formula parsing), so mail text is inert."""
    out = []
    for r in rows:
        tags = ", ".join(r["tags"])
        out.append([r["message_id"], r["subject"], r["sender"], r["summary"], r["permalink"],
                    r["category"], r["urgency"], tags, r["category"], r["urgency"], tags, ""])
    return out


def export_golden(sync, rows: list[dict], settings: Settings) -> dict:
    """sync: exporters.SheetsSync. Adds only new rows and refreshes dropdowns; never touches existing rows."""
    out = sync.append_new(GOLDEN_TAB, GOLDEN_HEADER, golden_sheet_rows(rows))
    sync.set_dropdowns(GOLDEN_TAB, {GOLDEN_HEADER.index("correct_category"): list(settings.categories),
                                    GOLDEN_HEADER.index("correct_urgency"): list(URGENCY_LEVELS)})
    return out


# ------------------------------------------------------------------------------------------ import
def _match(value: str, options: list[str], label_of=None) -> str | None:
    v = value.strip()
    for o in options:
        if o == v or o.casefold() == v.casefold():
            return o
    if label_of:
        hits = [o for o in options if normalize_label(label_of(o)) == normalize_label(v)]
        if len(hits) == 1:
            return hits[0]
    return None


def _suggest(value: str, options: list[str]) -> str:
    close = difflib.get_close_matches(value, options, n=1, cutoff=0.5)
    return f" (did you mean {close[0]!r}?)" if close else f" (allowed: {', '.join(options)})"


def parse_golden_sheet(values: list[list], settings: Settings, state: State) -> tuple[dict[str, dict], int]:
    """Sheet rows -> (golden records by message_id, number of rows you changed). Raises EvalError listing
    every problem with its sheet row number, so one pass fixes them all."""
    if not values or [c.strip() for c in values[0]] != GOLDEN_HEADER:
        raise EvalError(f"tab {GOLDEN_TAB!r} must start with the header: {', '.join(GOLDEN_HEADER)}")
    ix = {name: i for i, name in enumerate(GOLDEN_HEADER)}
    cats, tags = list(settings.categories), list(settings.tags)
    out: dict[str, dict] = {}
    errors: list[str] = []
    corrections = 0
    for n, raw in enumerate(values[1:], start=2):
        row = [str(c).strip() for c in raw] + [""] * (len(GOLDEN_HEADER) - len(raw))
        if not any(row):
            continue
        mid = row[ix["message_id"]]
        where = f"row {n}"
        if mid in out:
            errors.append(f"{where}: duplicate message_id {mid}")
            continue
        stored = state.get_message(mid)
        if stored is None:
            errors.append(f"{where}: message {mid!r} is not in the local database (was the row typed by hand?)")
            continue
        cat = _match(row[ix["correct_category"]], cats, lambda o: settings.categories[o].label)
        if cat is None:
            errors.append(f"{where}: correct_category {row[ix['correct_category']]!r} is not a category" + _suggest(row[ix['correct_category']], cats))
        urg = _match(row[ix["correct_urgency"]], list(URGENCY_LEVELS))
        if urg is None:
            errors.append(f"{where}: correct_urgency {row[ix['correct_urgency']]!r} must be one of {', '.join(URGENCY_LEVELS)}")
        tg = []
        for t in [x for x in re.split(r"[,;\s]+", row[ix["correct_tags"]].lower()) if x]:
            if t not in tags:
                errors.append(f"{where}: unknown tag {t!r}" + _suggest(t, tags))
            elif t not in tg:
                tg.append(t)
        if cat is None or urg is None:
            continue
        model_tags = sorted(x for x in re.split(r"[,;\s]+", row[ix["model_tags"]].lower()) if x)
        if (cat, urg, sorted(tg)) != (row[ix["model_category"]], row[ix["model_urgency"]], model_tags):
            corrections += 1
        out[mid] = {"message_id": mid, "thread_id": stored["thread_id"], "internal_ts": stored["internal_ts"],
                    "subject": stored["subject"], "sender": stored["sender"],
                    "truth": {"category": cat, "urgency": urg, "tags": sorted(tg)}, "note": row[ix["note"]],
                    "imported": int(time.time())}
    if errors:
        raise EvalError(f"{len(errors)} problem(s) in the {GOLDEN_TAB!r} tab:\n  " + "\n  ".join(errors))
    return out, corrections


# ------------------------------------------------------------------------------------------ prediction
def prompt_key(settings: Settings, clf: Classifier) -> str:
    """Identity of everything that shapes the RAW model answer. Rules and thresholds are deliberately not
    part of it: they are applied after the cache, so changing them costs no Gemini calls."""
    blob = json.dumps([settings.model, clf.system_prompt, clf.schema.model_json_schema()], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class RawCache:
    def __init__(self, key: str, path: Path | None = None):
        self.key, self.path = key, path or cache_path()
        self._all: dict[str, dict] = _load(self.path, {})
        self._entry = self._all.setdefault(key, {})
        self._dirty = False

    def get(self, mid: str) -> dict | None:
        return self._entry.get(mid)

    def put(self, mid: str, raw: dict) -> None:
        self._entry[mid] = raw
        self._dirty = True

    def clear(self) -> None:
        self._entry.clear()
        self._dirty = True

    def save(self) -> None:
        if not self._dirty:
            return
        self._all.pop(self.key)
        self._all[self.key] = self._entry               # most recently used goes last
        while len(self._all) > CACHE_KEYS_KEPT:
            self._all.pop(next(iter(self._all)))
        _save(self.path, self._all)
        self._dirty = False


@dataclass
class Predictions:
    preds: dict[str, Classified] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)
    cached: int = 0
    classified: int = 0


def predict(golden: dict[str, dict], settings: Settings, clf: Classifier, cache: RawCache, gmail_factory,
            progress=None) -> Predictions:
    """Current pipeline's answer for every golden email. Cache hits need no Gmail or Gemini access."""
    out, gmail = Predictions(), None
    try:
        for g in sorted(golden.values(), key=lambda g: -g["internal_ts"]):
            mid = g["message_id"]
            raw = cache.get(mid)
            email = Email(message_id=mid, thread_id=g["thread_id"], date="", internal_ts=g["internal_ts"],
                          sender=g["sender"], subject=g["subject"], body="")
            if raw is not None:
                out.cached += 1
            else:
                try:
                    gmail = gmail or gmail_factory()
                    email = gmail.get_email(mid, settings.max_body_chars)
                    raw = clf.raw(email)
                except Exception as ex:
                    out.failures[mid] = f"{type(ex).__name__}: {str(ex)[:160]}"
                    continue
                cache.put(mid, raw)
                out.classified += 1
                if out.classified % 10 == 0:
                    cache.save()
                if progress:
                    progress(out.classified, len(golden))
            out.preds[mid] = postprocess(email, raw, settings)
    finally:
        cache.save()
    return out


# ------------------------------------------------------------------------------------------ scoring
def would_archive(pred: Classified, sender: str, settings: Settings) -> bool:
    """True if the action policy would remove this mail from the inbox (mirrors actions.effective_ops)."""
    cat = settings.categories.get(pred.category)
    return (pred.urgency == "noise" and "INBOX" in settings.actions["noise"].remove_labels
            and not (cat and cat.never_archive)
            and not any(a.lower() in sender.lower() for a in settings.allowlist_senders))


@dataclass
class EvalResult:
    n: int = 0
    category_acc: float = 0.0
    urgency_acc: float = 0.0
    tags_exact_acc: float = 0.0
    tag_precision: float = 1.0
    tag_recall: float = 1.0
    unsafe_archive: list[dict] = field(default_factory=list)
    missed_urgent: list[dict] = field(default_factory=list)
    mismatches: list[dict] = field(default_factory=list)
    conf_category: dict = field(default_factory=dict)
    conf_urgency: dict = field(default_factory=dict)

    def verdict(self, s: Settings) -> list[str]:
        """Empty list = pass; otherwise one sentence per missed bar."""
        out = []
        if self.category_acc < s.eval_min_category_accuracy:
            out.append(f"category accuracy {self.category_acc:.1%} < {s.eval_min_category_accuracy:.0%}")
        if self.urgency_acc < s.eval_min_urgency_accuracy:
            out.append(f"urgency accuracy {self.urgency_acc:.1%} < {s.eval_min_urgency_accuracy:.0%}")
        if len(self.unsafe_archive) > s.eval_max_unsafe_archive:
            out.append(f"{len(self.unsafe_archive)} unsafe archive(s) > allowed {s.eval_max_unsafe_archive}")
        return out


def score(golden: dict[str, dict], preds: dict[str, Classified], settings: Settings) -> EvalResult:
    r = EvalResult()
    tp = fp = fn = 0
    cat_ok = urg_ok = tag_ok = 0
    for mid, p in preds.items():
        g = golden[mid]
        t = g["truth"]
        r.n += 1
        ptags = sorted(p.tags)
        c_ok, u_ok, g_ok = p.category == t["category"], p.urgency == t["urgency"], ptags == t["tags"]
        cat_ok += c_ok
        urg_ok += u_ok
        tag_ok += g_ok
        tp += len(set(ptags) & set(t["tags"]))
        fp += len(set(ptags) - set(t["tags"]))
        fn += len(set(t["tags"]) - set(ptags))
        r.conf_category[(t["category"], p.category)] = r.conf_category.get((t["category"], p.category), 0) + 1
        r.conf_urgency[(t["urgency"], p.urgency)] = r.conf_urgency.get((t["urgency"], p.urgency), 0) + 1
        item = {"message_id": mid, "subject": g["subject"], "sender": g["sender"], "truth": t,
                "got": {"category": p.category, "urgency": p.urgency, "tags": ptags}, "audit": p.rules}
        if not (c_ok and u_ok and g_ok):
            r.mismatches.append(item)
        if t["urgency"] != "noise" and would_archive(p, g["sender"], settings):
            r.unsafe_archive.append(item)
        if t["urgency"] == "urgent" and p.urgency != "urgent":
            r.missed_urgent.append(item)
    if r.n:
        r.category_acc, r.urgency_acc, r.tags_exact_acc = cat_ok / r.n, urg_ok / r.n, tag_ok / r.n
    r.tag_precision = tp / (tp + fp) if tp + fp else 1.0
    r.tag_recall = tp / (tp + fn) if tp + fn else 1.0
    return r


# ------------------------------------------------------------------------------------------ report + history
def _confusion(title: str, conf: dict, labels: list[str]) -> list[str]:
    short = lambda s: s if len(s) <= 14 else s[:13] + "…"
    out = [f"### {title} (rows = your answer, columns = pipeline)", "",
           "| | " + " | ".join(short(l) for l in labels) + " |", "|---|" + "---|" * len(labels)]
    for t in labels:
        out.append(f"| **{short(t)}** | " + " | ".join(str(conf.get((t, p), "") or "·") for p in labels) + " |")
    return out + [""]


def _line(i: dict) -> str:
    t, g = i["truth"], i["got"]
    diff = [f"{k}: {t[k]} → {g[k]}" for k in ("category", "urgency") if t[k] != g[k]]
    if t["tags"] != g["tags"]:
        diff.append(f"tags: {t['tags']} → {g['tags']}")
    return f"- **{i['subject'][:80]}** — {i['sender']}  \n  {'; '.join(diff) or 'ok'}" + (f"  \n  rules: {'; '.join(i['audit'])}" if i["audit"] else "")


def render_report(res: EvalResult, settings: Settings, meta: dict, previous: dict | None = None) -> str:
    bad = res.verdict(settings)
    d = lambda k, cur: f" ({cur - previous[k]:+.1%} vs last run)" if previous and k in previous else ""
    out = [f"# Eval — {meta['when']}",
           f"model `{meta['model']}` · prompt `{meta['key'][:8]}` · {res.n} scored"
           + (f" · {meta['failed']} could not be classified" if meta.get("failed") else "")
           + (f" · {meta['cached']} from cache" if meta.get("cached") else ""), "",
           f"## {'PASS' if not bad else 'FAIL'}" + ("" if not bad else " — " + "; ".join(bad)), "",
           "| metric | value | bar |", "|---|---|---|",
           f"| category accuracy | {res.category_acc:.1%}{d('category_acc', res.category_acc)} | ≥ {settings.eval_min_category_accuracy:.0%} |",
           f"| urgency accuracy | {res.urgency_acc:.1%}{d('urgency_acc', res.urgency_acc)} | ≥ {settings.eval_min_urgency_accuracy:.0%} |",
           f"| tags exact match | {res.tags_exact_acc:.1%}{d('tags_exact_acc', res.tags_exact_acc)} | |",
           f"| tag precision / recall | {res.tag_precision:.0%} / {res.tag_recall:.0%} | |",
           f"| unsafe archives | {len(res.unsafe_archive)} | ≤ {settings.eval_max_unsafe_archive} |",
           f"| urgent mail missed | {len(res.missed_urgent)} | |", ""]
    out += _confusion("Urgency", res.conf_urgency, list(URGENCY_LEVELS))
    out += _confusion("Category", res.conf_category, list(settings.categories))
    if res.unsafe_archive:
        out += [f"## Unsafe archives ({len(res.unsafe_archive)}) — you rated these normal/urgent but the pipeline would archive them", ""]
        out += [_line(i) for i in res.unsafe_archive] + [""]
    out += [f"## All mismatches ({len(res.mismatches)})", ""] + [_line(i) for i in res.mismatches] + [""]
    return "\n".join(out)


def history_entry(res: EvalResult, meta: dict) -> dict:
    return {"when": meta["when"], "model": meta["model"], "key": meta["key"][:8], "n": res.n,
            "category_acc": res.category_acc, "urgency_acc": res.urgency_acc, "tags_exact_acc": res.tags_exact_acc,
            "unsafe_archive": len(res.unsafe_archive), "missed_urgent": len(res.missed_urgent)}


def run_eval(settings: Settings, clf: Classifier, gmail_factory, *, golden: dict | None = None,
             cache: RawCache | None = None, history: Path | None = None, report: Path | None = None,
             progress=None, now: datetime | None = None) -> tuple[EvalResult, str, Predictions]:
    """Score the current pipeline against the golden set; writes the report and appends to the history."""
    golden = load_golden() if golden is None else golden
    if not golden:
        raise EvalError("no golden set yet: run `gmail-digest eval export`, correct the 'Golden' tab, then `eval import`")
    key = prompt_key(settings, clf)
    pr = predict(golden, settings, clf, cache or RawCache(key), gmail_factory, progress)
    if not pr.preds:
        raise EvalError("nothing could be classified: " + "; ".join(sorted(set(pr.failures.values()))[:3]))
    res = score(golden, pr.preds, settings)
    hp = history or history_path()
    hist = _load(hp, [])
    meta = {"when": (now or datetime.now()).strftime("%Y-%m-%d %H:%M"), "model": settings.model, "key": key,
            "failed": len(pr.failures), "cached": pr.cached}
    text = render_report(res, settings, meta, hist[-1] if hist else None)
    (report or report_path()).write_text(text, encoding="utf-8")
    _save(hp, [*hist, history_entry(res, meta)][-50:])
    return res, text, pr
