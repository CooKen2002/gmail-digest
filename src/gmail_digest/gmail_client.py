"""Thin Gmail wrapper. Only labels/read/star changes are exposed (no send, no delete)."""
from __future__ import annotations

import base64
import email.utils

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from .cleaning import clean_body
from .config import ALLOWED_SYSTEM_LABELS, SCOPES, data_dir
from .models import Email


class ReauthRequired(RuntimeError):
    """Token missing/expired (Testing-mode tokens last 7 days). Fix: run `gmail-digest auth`."""


def get_credentials(interactive: bool = False) -> Credentials:
    d = data_dir()
    tok, cred = d / "token.json", d / "credentials.json"
    creds = Credentials.from_authorized_user_file(str(tok), SCOPES) if tok.exists() else None
    if creds and creds.valid:
        return creds
    refreshed = False
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            refreshed = True
        except RefreshError:
            pass
    if not refreshed:
        if not interactive:
            raise ReauthRequired("Google login expired or missing. Run: gmail-digest auth")
        if not cred.exists():
            raise FileNotFoundError(f"Put your OAuth client file at {cred}")
        creds = InstalledAppFlow.from_client_secrets_file(str(cred), SCOPES).run_local_server(port=0)
    tok.write_text(creds.to_json(), encoding="utf-8")
    return creds


def _walk(payload: dict):
    yield payload
    for p in payload.get("parts", []) or []:
        yield from _walk(p)


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def parse_message(msg: dict, max_chars: int = 8000) -> Email:
    payload = msg["payload"]
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
    plain = html = ""
    for part in _walk(payload):
        data = part.get("body", {}).get("data")
        if not data:
            continue
        if part.get("mimeType") == "text/plain" and not plain:
            plain = _decode(data)
        elif part.get("mimeType") == "text/html" and not html:
            html = _decode(data)
    body = clean_body(plain, is_html=False, max_chars=max_chars) if plain else clean_body(html, is_html=True, max_chars=max_chars)
    return Email(
        message_id=msg["id"], thread_id=msg["threadId"], date=headers.get("date", ""),
        internal_ts=int(msg["internalDate"]) // 1000,
        sender=email.utils.parseaddr(headers.get("from", ""))[1] or headers.get("from", ""),
        subject=headers.get("subject", "(no subject)"), body=body, label_ids=msg.get("labelIds", []),
    )


class GmailClient:
    def __init__(self, service=None):
        self.creds = None if service else get_credentials()
        self.svc = service or build("gmail", "v1", credentials=self.creds, cache_discovery=False)

    def list_ids(self, query: str) -> list[str]:
        ids, token = [], None
        while True:
            r = self.svc.users().messages().list(userId="me", q=query, pageToken=token, maxResults=100).execute()
            ids += [m["id"] for m in r.get("messages", [])]
            token = r.get("nextPageToken")
            if not token:
                return ids

    def get_email(self, mid: str, max_chars: int = 8000) -> Email:
        return parse_message(self.svc.users().messages().get(userId="me", id=mid, format="full").execute(), max_chars)

    # labels ---------------------------------------------------------------------------------
    def list_labels(self) -> list[dict]:
        """[{id, name, type}] for every label, system labels included (type == 'system')."""
        r = self.svc.users().labels().list(userId="me").execute()
        return [{"id": l["id"], "name": l["name"], "type": l.get("type", "user")} for l in r.get("labels", [])]

    def create_label(self, name: str) -> str:
        r = self.svc.users().labels().create(userId="me", body={"name": name}).execute()
        return r["id"]

    def get_label_ids(self, ids: list[str]) -> dict[str, list[str]]:
        """Current label ids per message (fresh read). Messages that no longer exist are omitted."""
        from googleapiclient.errors import HttpError
        out: dict[str, list[str]] = {}
        for mid in ids:
            try:
                r = self.svc.users().messages().get(userId="me", id=mid, format="minimal").execute()
                out[mid] = r.get("labelIds", [])
            except HttpError as ex:
                if getattr(ex.resp, "status", None) != 404:
                    raise
        return out

    def modify(self, ids: list[str], add_ids: list[str], remove_ids: list[str]) -> None:
        """Add/remove LABEL IDS. Only user labels and UNREAD/STARRED/IMPORTANT/INBOX are ever allowed:
        no TRASH, SPAM, SENT or DRAFT, whatever a plan says."""
        for lab in [*add_ids, *remove_ids]:
            if lab not in ALLOWED_SYSTEM_LABELS and not lab.startswith("Label_"):
                raise ValueError(f"refusing to modify label id {lab!r}")
        for i in range(0, len(ids), 1000):
            self.svc.users().messages().batchModify(
                userId="me", body={"ids": ids[i:i + 1000], "addLabelIds": add_ids, "removeLabelIds": remove_ids}
            ).execute()
