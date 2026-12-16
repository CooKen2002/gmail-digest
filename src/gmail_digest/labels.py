"""Gmail label helpers. Normalization is deterministic and does NOT translate:
'Work' and 'Công việc' only match if one is listed as an alias in config."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass

AI_PREFIX = "AI/"


def normalize_label(name: str) -> str:
    """Accent-fold, casefold, collapse whitespace; ignore case/diacritics but keep hierarchy '/'."""
    s = unicodedata.normalize("NFKD", name.replace("đ", "d").replace("Đ", "D"))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"\s*/\s*", "/", s.casefold())
    return re.sub(r"\s+", " ", s).strip()


@dataclass
class ResolvedLabel:
    category: str
    name: str            # the Gmail label name that will be used (existing or to be created)
    id: str | None       # None while the label does not exist yet
    exists: bool
    via: str             # "label" | "alias" | "ai-prefixed" | "new"

    def to_dict(self) -> dict:
        return asdict(self)


class LabelResolver:
    """Maps each configured category to a Gmail label, reusing existing labels before creating any.

    Search order per category: its `label`, each alias, then `AI/<label>`. Built-in (system) labels are
    never matched. Nothing is created here: a missing label resolves to `AI/<label>` with exists=False
    so a dry run can show it; creation happens at apply time."""

    def __init__(self, gmail_labels: list[dict], settings):
        self.s = settings
        self.warnings: list[str] = []
        self._by_norm: dict[str, list[dict]] = {}
        for lab in gmail_labels:
            if lab.get("type") == "system":
                continue
            self._by_norm.setdefault(normalize_label(lab["name"]), []).append(lab)

    def _find(self, candidate: str) -> dict | None:
        hits = self._by_norm.get(normalize_label(candidate))
        if not hits:
            return None
        if len(hits) > 1:  # e.g. "Work" and "work": prefer the exact spelling, else alphabetical
            exact = [h for h in hits if h["name"] == candidate]
            pick = (exact or sorted(hits, key=lambda h: h["name"]))[0]
            self.warnings.append(f"{len(hits)} labels match {candidate!r} after normalization; using {pick['name']!r}")
            return pick
        return hits[0]

    def resolve(self, category: str) -> ResolvedLabel:
        c = self.s.categories[category]
        for i, cand in enumerate([c.label, *c.aliases]):
            hit = self._find(cand)
            if hit:
                return ResolvedLabel(category, hit["name"], hit["id"], True, "label" if i == 0 else "alias")
        pref = c.label if c.label.startswith(AI_PREFIX) else AI_PREFIX + c.label
        hit = self._find(pref)
        if hit:
            return ResolvedLabel(category, hit["name"], hit["id"], True, "ai-prefixed")
        return ResolvedLabel(category, pref, None, False, "new")

    def resolve_all(self) -> dict[str, ResolvedLabel]:
        return {name: self.resolve(name) for name in self.s.categories}
