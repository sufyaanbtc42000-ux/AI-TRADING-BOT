"""Telegram messages. A Telegram problem must never stop or slow down trading."""

import logging
import os
import time
from collections import deque

import requests

log = logging.getLogger(__name__)


class Telegram:
    def __init__(self, token: str = "", chat_id: str = "", prefix: str = ""):
        self.token = token.strip()
        self.chat_id = chat_id.strip()
        self.prefix = prefix
        self.outbox: deque[str] = deque(maxlen=200)
        self.retry_at = 0.0

    @classmethod
    def from_env(cls, prefix: str = "") -> "Telegram":
        return cls(os.getenv("TELEGRAM_BOT_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", ""), prefix)

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, text: str) -> None:
        """Queue a message and try to deliver it. Undelivered ones are retried."""
        log.info("Alert: %s", text.replace("\n", " | "))
        if self.configured:
            self.outbox.append(f"{self.prefix}{text}"[:4000])
            self.flush()

    def flush(self) -> None:
        while self.outbox and time.monotonic() >= self.retry_at:
            try:
                reply = self.call("sendMessage", chat_id=self.chat_id, text=self.outbox[0])
            except requests.RequestException as e:
                # The exception text contains the URL, and so the token. Log only its type.
                log.warning("Telegram unreachable (%s), will retry", type(e).__name__)
                self.retry_at = time.monotonic() + 30
                return
            if reply.get("ok"):
                self.outbox.popleft()
                continue
            log.warning("Telegram refused a message: %s", reply.get("description"))
            wait = (reply.get("parameters") or {}).get("retry_after")
            self.retry_at = time.monotonic() + (wait or 60)
            return

    def call(self, method: str, **params) -> dict:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        return requests.post(url, json=params, timeout=10).json()

    def chats(self) -> list[tuple[int, str]]:
        """Chats that messaged the bot recently, to help find the chat id."""
        reply = self.call("getUpdates")
        if not reply.get("ok"):
            raise ValueError(f"Telegram said: {reply.get('description')}")
        found = {}
        for update in reply["result"]:
            chat = (update.get("message") or {}).get("chat")
            if chat:
                found[chat["id"]] = chat.get("title") or chat.get("first_name") or "?"
        return list(found.items())
