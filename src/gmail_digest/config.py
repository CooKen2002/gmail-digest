"""Settings, paths and the deterministic action policy."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # py3.10
    import tomli as tomllib

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/spreadsheets",
]
ALLOWED_LABEL_PREFIX = "AI/"
ALLOWED_SYSTEM_LABELS = {"UNREAD", "STARRED", "IMPORTANT"}
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def data_dir() -> Path:
    home = os.environ.get("GMAIL_DIGEST_HOME")
    base = Path(home) if home else Path(os.environ.get("APPDATA", Path.home())) / "gmail-digest"
    base.mkdir(parents=True, exist_ok=True)
    return base


@dataclass
class Policy:
    add_labels: list[str] = field(default_factory=list)
    remove_labels: list[str] = field(default_factory=list)

    def validate(self) -> None:
        for lab in [*self.add_labels, *self.remove_labels]:
            if lab not in ALLOWED_SYSTEM_LABELS and not lab.startswith(ALLOWED_LABEL_PREFIX):
                raise ValueError(f"Label '{lab}' not permitted (only {ALLOWED_SYSTEM_LABELS} or AI/*)")


@dataclass
class Settings:
    model: str = "gemini-2.5-flash"
    max_body_chars: int = 8000
    min_seconds_between_llm_calls: float = 6.5
    max_retries: int = 3
    gmail_query_extra: str = ""
    excluded_senders: list[str] = field(default_factory=list)
    sheet_id: str = ""
    max_apply_messages: int = 50
    plan_ttl_minutes: int = 60
    policy: dict[str, Policy] = field(default_factory=dict)
    rules: list[dict] = field(default_factory=list)

    @property
    def base_query(self) -> str:
        q = "-in:spam -in:trash -in:sent -in:drafts"
        return f"{q} {self.gmail_query_extra}".strip()


def load_settings(path: Path | None = None) -> Settings:
    path = path or Path(os.environ.get("GMAIL_DIGEST_CONFIG", PROJECT_ROOT / "config" / "config.toml"))
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    g, m = raw.get("general", {}), raw.get("mcp", {})
    policy = {k: Policy(**v) for k, v in raw.get("policy", {}).items()}
    for p in policy.values():
        p.validate()
    return Settings(**g, **m, policy=policy, rules=raw.get("rules", []))
