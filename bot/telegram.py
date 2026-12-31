"""Telegram messages. A Telegram problem must never stop or slow down trading."""

import logging
import os
import time
from collections import deque

import requests

log = logging.getLogger(__name__)
FLUSH_SECONDS = 15
MAX_REFUSALS = 5


class Message(str):
    """A text with buttons under it: rows of (label, command) pairs. Pressing one is the
    same as typing its command. With `edit`, the text takes the place of the message with
    that number instead of being sent as a new one."""

    buttons: list[list[tuple[str, str]]]
    edit: int | None

    def __new__(cls, text: str, buttons=(), edit: int | None = None):
        made = super().__new__(cls, text)
        made.buttons = [list(row) for row in buttons]
        made.edit = edit
        return made


class Telegram:
    def __init__(self, token: str = "", chat_id: str = "", prefix: str = ""):
        self.token = token.strip()
        self.chat_id = chat_id.strip()
        self.prefix = prefix
        self.outbox: deque[str] = deque(maxlen=200)
        self.retry_at = 0.0
        self.refusals = 0
        self.sent_at: dict[str, float] = {}

    @classmethod
    def from_env(cls, prefix: str = "") -> "Telegram":
        return cls(os.getenv("TELEGRAM_BOT_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", ""), prefix)

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, text: str) -> None:
        """Queue a message. flush() delivers it, so that sending never delays an order."""
        log.info("Alert: %s", text.replace("\n", " | "))
        if self.configured:
            self.outbox.append(Message(f"{self.prefix}{text}"[:4000], getattr(text, "buttons", ()),
                                       getattr(text, "edit", None)))

    def send_once(self, key: str, text: str, every: float = 6 * 3600) -> None:
        """Like send(), but at most once per `every` seconds for each key."""
        now = time.monotonic()
        if key not in self.sent_at or now - self.sent_at[key] >= every:
            self.sent_at[key] = now
            self.send(text)

    def forget(self, key: str) -> None:
        """Let send_once() send this key, and any "key:..." below it, again straight away."""
        for known in [k for k in self.sent_at if k == key or k.startswith(f"{key}:")]:
            del self.sent_at[known]

    def flush(self) -> None:
        """Deliver what is queued. Anything that fails is kept and retried later."""
        give_up = time.monotonic() + FLUSH_SECONDS
        while self.outbox and self.retry_at <= time.monotonic() < give_up:
            try:
                first = self.outbox[0]
                rows = [[{"text": label, "callback_data": data} for label, data in row]
                        for row in getattr(first, "buttons", ())]
                extra = {"reply_markup": {"inline_keyboard": rows}} if rows else {}
                if getattr(first, "edit", None):
                    reply = self.call("editMessageText", chat_id=self.chat_id, message_id=first.edit,
                                      text=str(first), **extra)
                    if not reply.get("ok") and int(reply.get("error_code") or 0) == 400:
                        if "not modified" not in str(reply.get("description")):
                            # Too old or gone: it is sent as a new message instead.
                            self.outbox[0] = Message(str(first), first.buttons)
                            continue
                        reply = {"ok": True}  # it already says this
                else:
                    reply = self.call("sendMessage", chat_id=self.chat_id, text=str(first), **extra)
                ok, why = reply.get("ok"), reply.get("description")
                code = int(reply.get("error_code") or 0)
                wait = float((reply.get("parameters") or {}).get("retry_after") or 60)
            except Exception as e:  # whatever it is, it must not reach the trading loop
                # The exception text contains the URL, and so the token. Log only its type.
                log.warning("Telegram unreachable (%s), will retry", type(e).__name__)
                self.retry_at = time.monotonic() + 30
                return
            if ok:
                self.outbox.popleft()
                self.refusals = 0
                continue
            log.warning("Telegram refused a message: %s", why)
            # "Too many requests" (429) and Telegram's own faults (500 and up) say nothing
            # about the message: it is kept, and sent when Telegram works again.
            if code != 429 and code < 500:
                self.refusals += 1
                if self.refusals >= MAX_REFUSALS:  # do not let one bad message block the rest
                    self.outbox.popleft()
                    self.refusals = 0
            self.retry_at = time.monotonic() + wait
            return

    def call(self, method: str, **params) -> dict:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        return requests.post(url, json=params, timeout=10).json()

    def chats(self) -> list[tuple[int, str]]:
        """Chats that messaged the bot recently, to help find the chat id."""
        reply = self.call("getUpdates")
        if not reply.get("ok"):
            raise ValueError(
                f"Telegram said: {reply.get('description')}. Check TELEGRAM_BOT_TOKEN in .env."
            )
        found = {}
        for update in reply["result"]:
            chat = (update.get("message") or {}).get("chat")
            if chat:
                found[chat["id"]] = chat.get("title") or chat.get("first_name") or "?"
        return list(found.items())
