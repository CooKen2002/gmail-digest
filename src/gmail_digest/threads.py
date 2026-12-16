"""Group stored messages by Gmail thread for the digest: one row per thread."""
from __future__ import annotations

from dataclasses import dataclass

from .classification import URGENCY_RANK


@dataclass
class ThreadGroup:
    thread_id: str
    latest: dict          # newest message row (what the digest shows)
    urgency: str          # highest urgency among the thread's messages
    count: int            # messages in the group
    message_ids: list[str]


def group_threads(rows: list[dict]) -> list[ThreadGroup]:
    """Most urgent first, then newest first. Input rows are `messages` rows (State.messages_since)."""
    by_thread: dict[str, list[dict]] = {}
    for r in rows:
        by_thread.setdefault(r["thread_id"], []).append(r)
    groups = []
    for tid, msgs in by_thread.items():
        msgs.sort(key=lambda m: m["internal_ts"])
        top = max(msgs, key=lambda m: URGENCY_RANK[m["urgency"]])["urgency"]
        groups.append(ThreadGroup(tid, msgs[-1], top, len(msgs), [m["message_id"] for m in msgs]))
    groups.sort(key=lambda g: (-URGENCY_RANK[g.urgency], -g.latest["internal_ts"]))
    return groups
