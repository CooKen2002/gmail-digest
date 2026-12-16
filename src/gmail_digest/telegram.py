"""Telegram delivery: send-only, best-effort, with an outbox so failures are retried on the next run.

* Can only POST to the single configured chat id. Nothing here reads updates or accepts commands.
* The bot token never appears in logs, errors or the database (HTTP errors embed the URL, so they are scrubbed).
* A Telegram failure never raises into the pipeline and never blocks mailbox changes."""
from __future__ import annotations

import html
import logging
import os
import time

import requests

from .config import Settings
from .digest import mask
from .state import State

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 5          # total delivery attempts per message across runs
MAX_AGE_SECONDS = 48 * 3600  # an undelivered message older than this is dropped, not re-sent


class TelegramError(RuntimeError):
    pass


class TelegramClient:
    def __init__(self, token: str, chat_id: str, session=None, timeout: float = 15):
        self._token, self.chat_id = token, str(chat_id)
        self._session, self._timeout = session or requests.Session(), timeout

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "***")

    def send(self, text: str) -> None:
        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        body = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        try:
            r = self._session.post(url, json=body, timeout=self._timeout)
        except requests.RequestException as ex:
            raise TelegramError(self._scrub(f"{type(ex).__name__}: {ex}")[:300]) from None
        if r.status_code != 200:
            raise TelegramError(self._scrub(f"HTTP {r.status_code}: {r.text[:200]}"))


class Notifier:
    def __init__(self, state: State, client: TelegramClient, max_tries: int = 3, sleep=time.sleep):
        self.state, self.client, self.max_tries, self._sleep = state, client, max_tries, sleep

    def flush(self) -> dict:
        """Try every pending message (oldest first). Never raises."""
        sent = failed = 0
        try:
            self.state.expire_telegram(MAX_AGE_SECONDS)
            for item in self.state.pending_telegram(MAX_ATTEMPTS):
                attempts = item["attempts"]
                for i in range(self.max_tries):
                    if attempts >= MAX_ATTEMPTS:
                        break
                    try:
                        self.client.send(item["text"])
                        self.state.mark_telegram(item["id"], True)
                        sent += 1
                        break
                    except TelegramError as ex:
                        attempts += 1
                        failed += 1
                        self.state.mark_telegram(item["id"], False, str(ex))
                        log.warning("telegram send failed (attempt %d): %s", attempts, ex)
                        if i < self.max_tries - 1 and attempts < MAX_ATTEMPTS:
                            self._sleep(2 ** i)
        except Exception as ex:  # a notification problem must never break a run
            log.warning("telegram flush error: %s", type(ex).__name__)
        return {"sent": sent, "failed": failed}

    def send(self, run_id: str | None, kind: str, text: str) -> dict:
        self.state.enqueue_telegram(run_id, kind, text)
        return self.flush()

    def alert(self, message: str, run_id: str | None = None) -> dict:
        """Short operational alert (failed run, login expired). Text is masked and escaped."""
        return self.send(run_id, "alert", "⚠️ <b>gmail-digest</b>: " + html.escape(mask(message)[:500], quote=False))


def from_env(settings: Settings, state: State) -> Notifier | None:
    """None when Telegram is disabled or not configured (token/chat id come from .env, never from config)."""
    if not settings.telegram_enabled:
        return None
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        log.warning("telegram enabled but TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set")
        return None
    return Notifier(state, TelegramClient(token, chat))
