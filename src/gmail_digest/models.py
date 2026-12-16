"""Plain data models. The LLM output schema is built from config (schema_builder.py)."""
from __future__ import annotations

from pydantic import BaseModel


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
    """One classified email in flight: the cleaned email plus its stored-row dict (see Classified.to_row)."""
    email: Email
    classified: dict


class Failure(BaseModel):
    message_id: str
    subject: str
    internal_ts: int
    error: str
