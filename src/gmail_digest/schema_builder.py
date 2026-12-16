"""Build the Gemini output schema (a Pydantic model) from config at runtime.

One flat model: core fields (category, urgency, tags, summary) plus the union of every
category's configured fields. Field types are limited to text/number/date/list/url/table so
output stays validated. Category/urgency/tags are enums so the model cannot invent values."""
from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, create_model, field_validator

from .cleaning import clean_url, redact_secrets
from .config import URGENCY_LEVELS, FieldDef, Settings

DATE_HINT = " (ISO 8601: YYYY-MM-DD, or YYYY-MM-DDTHH:MM if a time is given)"


def _redact(v):
    if isinstance(v, str):
        return redact_secrets(v)
    if isinstance(v, list):
        return [redact_secrets(x) if isinstance(x, str) else x for x in v]
    return v


def _http_only(v):
    return clean_url(v) if isinstance(v, str) and v.lower().startswith(("http://", "https://")) else None


def _scalar(f: FieldDef):
    """(annotation, Field kwargs for the default) for a non-table field."""
    if f.type == "number":
        return Optional[float], {"default": None}
    if f.type == "list":
        return list[str], {"default_factory": list}
    return Optional[str], {"default": None}  # text, date, url


def _desc(f: FieldDef) -> str:
    return (f.description + (DATE_HINT if f.type == "date" else "")).strip()


def _row_model(f: FieldDef) -> type[BaseModel]:
    defs = {}
    for c in f.columns:
        ann, dflt = _scalar(c)
        defs[c.name] = (ann, Field(description=_desc(c), **dflt))
    urls = [c.name for c in f.columns if c.type == "url"]
    texts = [c.name for c in f.columns if c.type in ("text", "date")]
    validators = {}
    if urls:
        validators["_urls"] = field_validator(*urls, mode="before")(lambda cls, v: _http_only(v))
    if texts:
        validators["_texts"] = field_validator(*texts, mode="before")(lambda cls, v: _redact(v))
    return create_model(f"Row_{f.name}", __validators__=validators, **defs)


def build_extraction_model(settings: Settings) -> type[BaseModel]:
    if not settings.categories:
        raise ValueError("config has no [categories]; cannot build the extraction schema")
    cat_enum = Enum("CategoryName", {f"c{i}": n for i, n in enumerate(settings.categories)}, type=str)
    urgency_enum = Enum("Urgency", {u: u for u in URGENCY_LEVELS}, type=str)

    defs: dict = {
        "category": (cat_enum, Field(description="Primary category")),
        "urgency": (urgency_enum, Field(description="urgent = needs the user's action soon; normal; noise = ignorable/automated")),
        "summary": (str, Field(description="1-2 sentence summary in English; keep names/titles in the original language")),
    }
    if settings.tags:
        tag_enum = Enum("TagName", {f"t{i}": n for i, n in enumerate(settings.tags)}, type=str)
        defs["tags"] = (list[tag_enum], Field(default_factory=list, description="Zero or more tags that also apply"))

    # union of fields across categories (config validation guarantees consistent types)
    merged: dict[str, tuple[FieldDef, list[str]]] = {}
    for c in settings.categories.values():
        for f in c.fields:
            merged.setdefault(f.name, (f, []))[1].append(c.name)

    urls, texts = [], []
    for name, (f, owners) in merged.items():
        d = f"{_desc(f)} Used for: {', '.join(owners)}.".strip()
        if f.type == "table":
            defs[name] = (list[_row_model(f)], Field(default_factory=list, description=d))
            continue
        ann, dflt = _scalar(f)
        defs[name] = (ann, Field(description=d, **dflt))
        if f.type == "url":
            urls.append(name)
        elif f.type in ("text", "date", "list"):
            texts.append(name)

    validators = {"_texts": field_validator("summary", *texts, mode="before")(lambda cls, v: _redact(v))}
    if urls:
        validators["_urls"] = field_validator(*urls, mode="before")(lambda cls, v: _http_only(v))
    return create_model("Extraction", __config__=ConfigDict(extra="ignore"), __validators__=validators, **defs)


def category_field_names(settings: Settings, category: str) -> list[str]:
    return [f.name for f in settings.categories[category].fields]
