"""Settings, paths, config validation and the deterministic action policy."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # py3.10
    import tomli as tomllib

from .labels import normalize_label

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/spreadsheets",
]
ALLOWED_SYSTEM_LABELS = {"UNREAD", "STARRED", "IMPORTANT", "INBOX"}
URGENCY_LEVELS = ("urgent", "normal", "noise")
FIELD_TYPES = {"text", "number", "date", "list", "url", "table"}
COLUMN_TYPES = {"text", "number", "date", "url"}
RESERVED_LABELS = {"inbox", "spam", "trash", "sent", "drafts", "draft", "starred", "important", "unread",
                   "chats", "snoozed", "scheduled", "all mail"}
CORE_FIELDS = {"category", "urgency", "tags", "summary"}  # always present, not configurable
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ConfigError(ValueError):
    """Raised at load time with a message that names the offending config key."""


def data_dir() -> Path:
    home = os.environ.get("GMAIL_DIGEST_HOME")
    base = Path(home) if home else Path(os.environ.get("APPDATA", Path.home())) / "gmail-digest"
    base.mkdir(parents=True, exist_ok=True)
    return base


@dataclass
class FieldDef:
    name: str
    type: str
    description: str = ""
    columns: list["FieldDef"] = field(default_factory=list)  # only for type == "table"
    required: bool = False  # table column: rows missing it are dropped

    def signature(self) -> tuple:
        return (self.type, tuple((c.name, c.type) for c in self.columns))


@dataclass
class CategoryDef:
    name: str
    label: str
    aliases: list[str] = field(default_factory=list)
    description: str = ""
    never_archive: bool = False
    highlight: bool = False  # normal-urgency mail of this category still appears among the top items
    min_urgency: str = ""  # floor: urgency is never lowered below this (e.g. Jobs -> "normal")
    requires: str = ""  # field that must be non-empty, else the email falls back to fallback_category
    fields: list[FieldDef] = field(default_factory=list)


@dataclass
class ActionDef:
    """Extra Gmail changes per urgency level (the category label is always added by the resolver)."""
    add_labels: list[str] = field(default_factory=list)
    remove_labels: list[str] = field(default_factory=list)


@dataclass
class Settings:
    model: str = "gemini-3.5-flash-lite"
    max_body_chars: int = 8000
    min_seconds_between_llm_calls: float = 6.5
    max_retries: int = 3
    gmail_query_extra: str = ""
    excluded_senders: list[str] = field(default_factory=list)
    allowlist_senders: list[str] = field(default_factory=list)  # never archived
    sheet_id: str = ""
    schedule_time: str = "08:00"
    fallback_category: str = ""          # used when a category's required field is empty
    link_blocklist: list[str] = field(default_factory=list)  # regexes; url cells matching them drop the row
    urgent_within_days: int = 3          # a date field this close (or recently overdue) makes mail urgent
    max_apply_messages: int = 50
    plan_ttl_minutes: int = 60
    eval_min_category_accuracy: float = 0.90   # `eval run` fails below these (see [eval] in config)
    eval_min_urgency_accuracy: float = 0.85
    eval_max_unsafe_archive: int = 0           # mail the pipeline would archive although you rated it normal/urgent
    telegram_enabled: bool = False
    telegram_max_items: int = 10
    rules: list[dict] = field(default_factory=list)
    categories: dict[str, CategoryDef] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)
    actions: dict[str, ActionDef] = field(default_factory=dict)

    @property
    def base_query(self) -> str:
        q = "-in:spam -in:trash -in:sent -in:drafts"
        return f"{q} {self.gmail_query_extra}".strip()


# ---------------------------------------------------------------- parsing
_IDENT = re.compile(r"^[a-z][a-z0-9_]*$")


def _parse_field(raw: dict, where: str, allowed: set[str], top_level: bool = True) -> FieldDef:
    name, typ = raw.get("name"), raw.get("type")
    if not isinstance(name, str) or not _IDENT.match(name):
        raise ConfigError(f"{where}: field name {name!r} must be lowercase letters/digits/underscore")
    if top_level and name in CORE_FIELDS:
        raise ConfigError(f"{where}: '{name}' is a built-in field and cannot be redefined")
    if typ not in allowed:
        raise ConfigError(f"{where}.{name}: type {typ!r} not allowed (use one of {sorted(allowed)})")
    cols = []
    if typ == "table":
        raw_cols = raw.get("columns") or []
        if not raw_cols:
            raise ConfigError(f"{where}.{name}: type 'table' needs a non-empty 'columns' list")
        cols = [_parse_field(c, f"{where}.{name}.columns", COLUMN_TYPES, top_level=False) for c in raw_cols]
        if len({c.name for c in cols}) != len(cols):
            raise ConfigError(f"{where}.{name}: duplicate column names")
    return FieldDef(name=name, type=typ, description=raw.get("description", ""), columns=cols,
                    required=bool(raw.get("required", False)))


def _parse_categories(raw: dict) -> dict[str, CategoryDef]:
    out: dict[str, CategoryDef] = {}
    for name, c in raw.items():
        where = f"categories.{name!r}"
        label = c.get("label")
        if not label or not isinstance(label, str):
            raise ConfigError(f"{where}: 'label' (Gmail label name) is required")
        fields = [_parse_field(f, where, FIELD_TYPES) for f in c.get("fields", [])]
        if len({f.name for f in fields}) != len(fields):
            raise ConfigError(f"{where}: duplicate field names")
        out[name] = CategoryDef(name=name, label=label, aliases=list(c.get("aliases", [])),
                                description=c.get("description", ""),
                                never_archive=bool(c.get("never_archive", False)), highlight=bool(c.get("highlight", False)),
                                min_urgency=c.get("min_urgency", ""), requires=c.get("requires", ""), fields=fields)
    return out


def _validate(s: Settings) -> None:
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", s.schedule_time):
        raise ConfigError(f"general.schedule_time {s.schedule_time!r} must look like '08:00'")
    if not 1 <= s.telegram_max_items <= 20:
        raise ConfigError("telegram.max_items must be between 1 and 20")
    for name, v in (("min_category_accuracy", s.eval_min_category_accuracy), ("min_urgency_accuracy", s.eval_min_urgency_accuracy)):
        if not 0 <= v <= 1:
            raise ConfigError(f"eval.{name} must be between 0 and 1")
    if s.eval_max_unsafe_archive < 0:
        raise ConfigError("eval.max_unsafe_archive must be >= 0")
    if s.urgent_within_days < 0:
        raise ConfigError("general.urgent_within_days must be >= 0")
    for pat in s.link_blocklist:
        try:
            re.compile(pat)
        except re.error as ex:
            raise ConfigError(f"general.link_blocklist: bad regex {pat!r}: {ex}") from ex
    all_fields = {f.name: f for c in s.categories.values() for f in c.fields}
    if s.categories:
        if s.fallback_category and s.fallback_category not in s.categories:
            raise ConfigError(f"general.fallback_category {s.fallback_category!r} is not a defined category")
        for c in s.categories.values():
            if c.min_urgency and c.min_urgency not in URGENCY_LEVELS:
                raise ConfigError(f"categories.{c.name!r}: min_urgency must be one of {list(URGENCY_LEVELS)}")
            if normalize_label(c.label) in RESERVED_LABELS:
                raise ConfigError(f"categories.{c.name!r}: label {c.label!r} is a built-in Gmail label; pick another name")
            if sum(f.type == "table" for f in c.fields) > 1:
                raise ConfigError(f"categories.{c.name!r}: at most one 'table' field per category")
            if c.requires and c.requires not in {f.name for f in c.fields}:
                raise ConfigError(f"categories.{c.name!r}: requires {c.requires!r} is not one of its fields")
        # one global definition per field name (the AI output schema is flat across categories)
        seen: dict[str, tuple] = {}
        for c in s.categories.values():
            for f in c.fields:
                if f.name in seen and seen[f.name] != f.signature():
                    raise ConfigError(f"field '{f.name}' is defined with different types in different categories")
                seen[f.name] = f.signature()
        owners: dict[str, str] = {}
        for c in s.categories.values():
            for n in [c.label, *c.aliases]:
                key = normalize_label(n)
                if owners.setdefault(key, c.name) != c.name:
                    raise ConfigError(f"label/alias {n!r} of '{c.name}' collides with '{owners[key]}' after normalization")
        if set(s.actions) != set(URGENCY_LEVELS):
            raise ConfigError(f"[actions] must define exactly {list(URGENCY_LEVELS)}; got {sorted(s.actions)}")
    for lvl, a in s.actions.items():
        for lab in [*a.add_labels, *a.remove_labels]:
            if lab not in ALLOWED_SYSTEM_LABELS:
                raise ConfigError(f"actions.{lvl}: label {lab!r} not allowed (only {sorted(ALLOWED_SYSTEM_LABELS)})")
    for i, r in enumerate(s.rules):
        where = f"rules[{i}]"
        if r.get("field") not in ("sender", "subject"):
            raise ConfigError(f"{where}: field must be 'sender' or 'subject'")
        try:
            re.compile(r.get("pattern", ""))
        except re.error as ex:
            raise ConfigError(f"{where}: bad regex: {ex}") from ex
        if not (r.get("category") or r.get("urgency") or r.get("add_tags")):
            raise ConfigError(f"{where}: must set at least one of category / urgency / add_tags")
        if r.get("category") and s.categories and r["category"] not in s.categories:
            raise ConfigError(f"{where}: unknown category {r['category']!r}")
        if r.get("urgency") and r["urgency"] not in URGENCY_LEVELS:
            raise ConfigError(f"{where}: urgency must be one of {list(URGENCY_LEVELS)}")
        unknown = [n for n in r.get("clear_fields", []) if n not in all_fields]
        if unknown:
            raise ConfigError(f"{where}: clear_fields names unknown fields {unknown}")
        bad = [t for t in r.get("add_tags", []) if t not in s.tags]
        if bad:
            raise ConfigError(f"{where}: unknown tags {bad}")


def load_settings(path: Path | None = None) -> Settings:
    path = path or Path(os.environ.get("GMAIL_DIGEST_CONFIG", PROJECT_ROOT / "config" / "config.toml"))
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    g, m, tg = dict(raw.get("general", {})), raw.get("mcp", {}), raw.get("telegram", {})
    ev = raw.get("eval", {})
    s = Settings(
        **g, **m, rules=raw.get("rules", []),
        eval_min_category_accuracy=float(ev.get("min_category_accuracy", 0.90)),
        eval_min_urgency_accuracy=float(ev.get("min_urgency_accuracy", 0.85)),
        eval_max_unsafe_archive=int(ev.get("max_unsafe_archive", 0)),
        telegram_enabled=bool(tg.get("enabled", False)), telegram_max_items=int(tg.get("max_items", 10)),
        categories=_parse_categories(raw.get("categories", {})),
        tags=dict(raw.get("tags", {})),
        actions={k: ActionDef(**v) for k, v in raw.get("actions", {}).items()},
    )
    _validate(s)
    return s
