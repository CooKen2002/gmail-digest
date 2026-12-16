"""Pydantic schemas: LLM output and persisted records."""
from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field, field_validator

from .cleaning import clean_url, redact_secrets


class Category(str, Enum):
    WORK = "Work / Action required"
    INVOICE = "Invoices / Billing"
    NEWS = "Notifications / Newsletters"
    JOBS = "Jobs / Hiring"
    OTHER = "Personal / Other"


class Job(BaseModel):
    title: str
    link: str | None = None
    company: str | None = None
    summary: str | None = Field(None, description="Short description incl. key requirements")

    @field_validator("link")
    @classmethod
    def _http_only(cls, v):
        return clean_url(v) if v and v.lower().startswith(("http://", "https://")) else None


class Extraction(BaseModel):
    """Flat schema (Gemini response_schema handles flat objects most reliably)."""
    category: Category
    summary: str = Field(description="1-2 sentence summary")
    action_items: list[str] = []
    deadline: str | None = None
    priority: str | None = Field(None, description="high|medium|low")
    vendor: str | None = None
    amount: float | None = None
    currency: str | None = None
    due_date: str | None = None
    invoice_no: str | None = None
    link: str | None = None
    jobs: list[Job] = []

    @field_validator("link")
    @classmethod
    def _http_only(cls, v):
        return clean_url(v) if v and v.lower().startswith(("http://", "https://")) else None

    @field_validator("summary", "deadline", mode="before")
    @classmethod
    def _redact(cls, v):
        return redact_secrets(v) if isinstance(v, str) else v

    @field_validator("action_items", mode="before")
    @classmethod
    def _redact_list(cls, v):
        return [redact_secrets(x) if isinstance(x, str) else x for x in v] if isinstance(v, list) else v


class Email(BaseModel):
    message_id: str
    thread_id: str
    date: str
    internal_ts: int  # epoch seconds
    sender: str
    subject: str
    body: str
    label_ids: list[str] = []

    @property
    def permalink(self) -> str:
        return f"https://mail.google.com/mail/u/0/#all/{self.thread_id}"


class Record(BaseModel):
    email: Email
    extraction: Extraction
    classified: dict | None = None  # v2 row for SQLite (urgency, tags, fields, rules)


class Failure(BaseModel):
    message_id: str
    subject: str
    internal_ts: int
    error: str
