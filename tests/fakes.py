"""Shared test doubles. FakeMailbox mimics the parts of GmailClient the pipeline and actions use,
including per-message label state and the same label-id guard as the real client."""
from gmail_digest.config import ALLOWED_SYSTEM_LABELS

SYSTEM = [{"id": i, "name": i, "type": "system"} for i in
          ("INBOX", "UNREAD", "STARRED", "IMPORTANT", "TRASH", "SPAM", "SENT", "DRAFT")]


class FakeMailbox:
    creds = None

    def __init__(self, emails=(), user_labels=(), msg_labels=None):
        self.emails = {e.message_id: e for e in emails}
        self.user_labels = [dict(l) for l in user_labels]          # [{id, name, type: 'user'}]
        self.msg_labels = {mid: list(msg_labels.get(mid, ["INBOX", "UNREAD"]) if msg_labels else ["INBOX", "UNREAD"])
                           for mid in self.emails}
        self.modified = []   # (ids, add, remove) per API call
        self.created = []    # label names created

    # reading
    def list_ids(self, q):
        self.last_query = q
        return list(self.emails)

    def get_email(self, mid, n=8000):
        e = self.emails[mid]
        return e.model_copy(update={"label_ids": list(self.msg_labels[mid])})

    def list_labels(self):
        return [*SYSTEM, *self.user_labels]

    def get_label_ids(self, ids):
        return {m: list(self.msg_labels[m]) for m in ids if m in self.msg_labels}

    # writing
    def create_label(self, name):
        lid = f"Label_{len(self.user_labels) + 1}"
        self.user_labels.append({"id": lid, "name": name, "type": "user"})
        self.created.append(name)
        return lid

    def modify(self, ids, add_ids, remove_ids):
        for lab in [*add_ids, *remove_ids]:
            if lab not in ALLOWED_SYSTEM_LABELS and not lab.startswith("Label_"):
                raise ValueError(f"refusing to modify label id {lab!r}")
        self.modified.append((list(ids), list(add_ids), list(remove_ids)))
        for m in ids:
            cur = [x for x in self.msg_labels[m] if x not in remove_ids]
            self.msg_labels[m] = cur + [x for x in add_ids if x not in cur]
