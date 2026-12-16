"""Deterministic mailbox actions: plan -> (preview | apply) -> undo.

The LLM never chooses actions. Per message: category label + the [actions.<urgency>] changes from config,
then hard safety rules (below) strip anything that would hide mail that must stay visible. Every applied
change records before/after labels in SQLite so `undo` can restore it."""
from __future__ import annotations

import time

from .config import ALLOWED_SYSTEM_LABELS, Settings
from .labels import LabelResolver, ResolvedLabel
from .models import Record
from .state import State

NEW = "<new>"  # placeholder id for a category label that does not exist yet (preview only)


def effective_ops(item: dict, before: list[str], s: Settings, cat_label: str) -> tuple[list[str], list[str], list[str]]:
    """(add_ids, remove_ids, notes) for one message given its CURRENT label ids.

    Hard rules, in code and not configurable:
      * urgent mail never loses INBOX or UNREAD
      * INBOX is never removed for never_archive categories, starred mail or allowlisted senders
    """
    add = [*item["add"], cat_label]
    remove = list(item["remove"])
    notes: list[str] = []
    cat = s.categories.get(item["category"])
    sender = (item.get("sender") or "").lower()

    if item["urgency"] == "urgent":
        kept = [x for x in remove if x in ("INBOX", "UNREAD")]
        if kept:
            remove = [x for x in remove if x not in kept]
            notes.append("urgent: stays unread in inbox")
    if "INBOX" in remove:
        reason = ("never-archive category" if cat and cat.never_archive else
                  "starred" if "STARRED" in before else
                  "allowlisted sender" if any(a.lower() in sender for a in s.allowlist_senders) else "")
        if reason:
            remove.remove("INBOX")
            notes.append(f"kept in inbox: {reason}")

    add_ids = [x for i, x in enumerate(add) if x not in before and x not in add[:i] and x not in remove]
    remove_ids = [x for i, x in enumerate(remove) if x in before and x not in remove[:i]]
    return add_ids, remove_ids, notes


def build_plan(records: list[Record], settings: Settings, resolver: LabelResolver) -> dict:
    """Pure planning (no Gmail writes). Plan is JSON-serializable and self-contained."""
    labels = {n: r.to_dict() for n, r in resolver.resolve_all().items()}
    items = []
    for r in records:
        c = r.classified
        if not c or c["category"] not in labels:
            continue
        a = settings.actions[c["urgency"]]
        item = {"message_id": r.email.message_id, "subject": r.email.subject, "sender": r.email.sender,
                "category": c["category"], "urgency": c["urgency"],
                "add": list(a.add_labels), "remove": list(a.remove_labels)}
        lab = labels[c["category"]]
        eff_add, eff_remove, notes = effective_ops(item, r.email.label_ids, settings, lab["id"] or NEW)
        items.append({**item, "preview_add": eff_add, "preview_remove": eff_remove, "notes": notes})
    return {"labels": labels, "items": items, "warnings": list(resolver.warnings)}


def describe_plan(plan: dict) -> list[str]:
    """Human-readable summary for --dry-run and logs."""
    used = {i["category"] for i in plan["items"]}
    lines = []
    for cat, lab in plan["labels"].items():
        if cat in used:
            how = {"new": "will CREATE", "alias": "reuse existing (alias)", "label": "reuse existing",
                   "ai-prefixed": "reuse existing"}[lab["via"]]
            lines.append(f"  label  {cat:30} -> {lab['name']!r}  ({how})")
    kept = sum(1 for i in plan["items"] if any(x.startswith("kept in inbox") for x in i["notes"]))
    lines.append(f"  {len(plan['items'])} messages: starred {sum('STARRED' in i['preview_add'] for i in plan['items'])}, "
                 f"important {sum('IMPORTANT' in i['preview_add'] for i in plan['items'])}, "
                 f"marked read {sum('UNREAD' in i['preview_remove'] for i in plan['items'])}, "
                 f"archived {sum('INBOX' in i['preview_remove'] for i in plan['items'])}, "
                 f"kept in inbox by safety rules {kept}")
    lines += [f"  warning: {w}" for w in plan.get("warnings", [])]
    return lines


def _validate_plan(plan: dict, settings: Settings) -> None:
    """Defence in depth for stored plans (MCP): only configured categories/labels and the four allowed
    system labels. A tampered plan cannot name arbitrary labels."""
    for cat, lab in plan["labels"].items():
        c = settings.categories.get(cat)
        if c is None:
            raise ValueError(f"plan names unknown category {cat!r}")
        if not lab["exists"] and lab["name"] != (c.label if c.label.startswith("AI/") else "AI/" + c.label):
            raise ValueError(f"plan would create label {lab['name']!r}, which config does not define")
    for it in plan["items"]:
        bad = [x for x in [*it["add"], *it["remove"]] if x not in ALLOWED_SYSTEM_LABELS]
        if bad:
            raise ValueError(f"plan contains disallowed labels {bad}")
        if it["category"] not in plan["labels"]:
            raise ValueError(f"plan item has unknown category {it['category']!r}")


def apply_plan(plan: dict, gmail, state: State, settings: Settings, run_id: str, source: str) -> dict:
    """Create missing category labels, re-read each message's CURRENT labels, apply, record before/after.
    Returns {"applied": n, "archived": n, "created_labels": [...]}."""
    _validate_plan(plan, settings)
    created = []
    cat_ids: dict[str, str] = {}
    needed = {i["category"] for i in plan["items"]}
    for cat in needed:
        lab = plan["labels"][cat]
        if lab["exists"]:
            cat_ids[cat] = lab["id"]
        else:
            cat_ids[cat] = gmail.create_label(lab["name"])
            created.append(lab["name"])

    fresh = gmail.get_label_ids([i["message_id"] for i in plan["items"]])
    groups: dict[tuple, list[tuple[str, list[str]]]] = {}
    for it in plan["items"]:
        before = fresh.get(it["message_id"])
        if before is None:
            continue  # message vanished
        add_ids, remove_ids, _ = effective_ops(it, before, settings, cat_ids[it["category"]])
        if add_ids or remove_ids:
            groups.setdefault((tuple(add_ids), tuple(remove_ids)), []).append((it["message_id"], before))

    applied = archived = 0
    for (add_ids, remove_ids), msgs in groups.items():
        gmail.modify([m for m, _ in msgs], list(add_ids), list(remove_ids))
        for mid, before in msgs:  # recorded right after each successful call: partial runs stay undoable
            after = [x for x in before if x not in remove_ids] + [x for x in add_ids if x not in before]
            state.record_mutation(run_id, mid, before, after)
        applied += len(msgs)
        archived += len(msgs) if "INBOX" in remove_ids else 0
    stats = {"applied": applied, "archived": archived, "created_labels": created}
    state.audit(source, stats)
    return stats


def apply_stored_plan(plan_id: str, gmail, state: State, settings: Settings) -> dict:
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
    stats = apply_plan(p["payload"], gmail, state, settings, f"mcp-{plan_id}", f"mcp:{plan_id}")
    state.mark_plan_applied(plan_id)
    return stats


def undo_run(run_id: str, gmail, state: State, execute: bool = False) -> dict:
    """Restore what a run changed, and ONLY that: labels we added are removed, labels we removed are put
    back, and anything you changed yourself since then is left alone. Created labels are not deleted.
    Without execute=True nothing is written (preview)."""
    muts = state.active_mutations(run_id)
    current = gmail.get_label_ids([m["message_id"] for m in muts])
    groups: dict[tuple, list[dict]] = {}
    for m in muts:
        now = current.get(m["message_id"])
        if now is None:
            continue
        add_back = [x for x in m["before"] if x not in m["after"] and x not in now]
        drop = [x for x in m["after"] if x not in m["before"] and x in now]
        if add_back or drop:
            groups.setdefault((tuple(add_back), tuple(drop)), []).append(m)
    summary = {"run_id": run_id, "recorded": len(muts), "to_restore": sum(len(v) for v in groups.values()), "restored": 0}
    if not execute:
        return summary
    for (add_back, drop), ms in groups.items():
        gmail.modify([m["message_id"] for m in ms], list(add_back), list(drop))
        state.mark_undone([m["id"] for m in ms])
        summary["restored"] += len(ms)
    state.mark_undone([m["id"] for m in state.active_mutations(run_id)])  # moot ones (already reverted by hand)
    state.audit(f"undo:{run_id}", summary)
    return summary
