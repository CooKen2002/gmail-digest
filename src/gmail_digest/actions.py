"""Deterministic mailbox action planning and guarded apply."""
from __future__ import annotations

import time

from .config import Settings
from .gmail_client import GmailClient
from .models import Record
from .state import State


def build_plan(records: list[Record], settings: Settings) -> dict:
    items = []
    for r in records:
        pol = settings.policy.get(r.extraction.category.value)
        if not pol:
            continue
        items.append({"message_id": r.email.message_id, "subject": r.email.subject,
                      "category": r.extraction.category.value,
                      "add": pol.add_labels, "remove": pol.remove_labels})
    return {"items": items}


def _group(items: list[dict]) -> dict[tuple, list[str]]:
    g: dict[tuple, list[str]] = {}
    for it in items:
        g.setdefault((tuple(it["add"]), tuple(it["remove"])), []).append(it["message_id"])
    return g


def apply_plan(plan: dict, gmail: GmailClient, state: State, source: str) -> int:
    n = 0
    for (add, remove), ids in _group(plan["items"]).items():
        gmail.modify(ids, list(add), list(remove))
        n += len(ids)
    state.audit(source, {"applied": n})
    return n


def apply_stored_plan(plan_id: str, gmail: GmailClient, state: State, settings: Settings) -> int:
    """MCP path: only a previously previewed, unexpired, unapplied plan within the cap."""
    p = state.get_plan(plan_id)
    if not p:
        raise ValueError("unknown plan_id")
    if p["applied"]:
        raise ValueError("plan already applied")
    if time.time() - p["created"] > settings.plan_ttl_minutes * 60:
        raise ValueError("plan expired; preview again")
    if len(p["payload"]["items"]) > settings.max_apply_messages:
        raise ValueError(f"plan exceeds cap of {settings.max_apply_messages} messages")
    n = apply_plan(p["payload"], gmail, state, f"mcp:{plan_id}")
    state.mark_plan_applied(plan_id)
    return n
