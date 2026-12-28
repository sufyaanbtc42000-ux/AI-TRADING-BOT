"""Real-life news the bot takes into account: the week's economic calendar, so that no trade
is opened just before or after a release that moves the dollar, and headlines for the owner
to read on Telegram. The bot does not guess a direction from any of it.

Nothing here may hold up or stop trading: every fault ends in "not known"."""

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree

import requests

log = logging.getLogger(__name__)
CALENDAR = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
HEADLINES = "https://news.google.com/rss/search"
EVERY = 6 * 3600  # the calendar is fetched this often
AGAIN = 1800  # after a failure
STALE = 3 * 86400  # an older calendar is not relied on
HEADLINES_SECONDS = 900
TIMEOUT = 5
LIMIT = 2_000_000  # bytes: anything bigger is not what was asked for


@dataclass(frozen=True)
class Event:
    at: float  # seconds since 1970, UTC
    title: str
    currency: str
    impact: str  # "High", "Medium", "Low" or "Holiday"

    def when(self) -> str:
        return datetime.fromtimestamp(self.at, timezone.utc).strftime("%a %d %b %H:%M")


def week_end(last: float) -> float:
    """When a calendar is out of date whose last entry is at this moment: on the Monday
    morning after it, at 06:00 UTC. It lists one week, and no release for the dollar comes
    earlier in a week than that."""
    day = datetime.fromtimestamp(last + 6 * 3600, timezone.utc)  # a week's last entry is never on a Monday morning
    monday = day.replace(hour=6, minute=0, second=0, microsecond=0) + timedelta(days=-day.weekday() % 7)
    return (monday if monday > day else monday + timedelta(days=7)).timestamp()


def get(url: str, **params) -> str:
    """A page from the internet as text. Raises when it does not come, or is too big."""
    reply = requests.get(url, params=params, timeout=TIMEOUT, headers={"User-Agent": "Mozilla/5.0 (feed reader)"})
    reply.raise_for_status()
    if len(reply.content) > LIMIT:
        raise ValueError("too big")
    return reply.text


def read(text: str) -> list[Event]:
    """The calendar as it comes. A row that cannot be read is left out."""
    events = []
    for row in json.loads(text):
        try:
            at = datetime.fromisoformat(str(row["date"])).timestamp()
            events.append(Event(at, str(row["title"])[:80], str(row["country"])[:8], str(row["impact"])))
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(events, key=lambda e: e.at)


def titles(text: str, most: int) -> list[str]:
    """The newest headlines of a feed, each one once."""
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError("not a plain feed")
    found: list[str] = []
    for item in ElementTree.fromstring(text).iter("item"):
        title = " ".join((item.findtext("title") or "").split())[:160]
        if title and title not in found:
            found.append(title)
        if len(found) >= most:
            break
    return found


class News:
    def __init__(self, path: Path | None = None, fetch=get):
        self.path, self.fetch = path, fetch
        self.events: list[Event] = []
        self.at = 0.0  # when the calendar was last fetched
        self.tried = 0.0
        self.heads: dict[str, tuple[float, list[str]]] = {}
        try:
            if path:
                kept = json.loads(path.read_text(encoding="utf-8"))
                self.events, self.at = read(kept["text"]), float(kept["at"])
        except (OSError, ValueError, KeyError, TypeError):
            pass  # not there yet, or not readable: fetched anew

    @property
    def known(self) -> bool:
        """Whether the calendar can be relied on: fetched in the last days, and this week's.
        An empty one, or one whose week is over, says nothing about what is due now."""
        now = time.time()
        return bool(self.events) and now - self.at < STALE and now < week_end(self.events[-1].at)

    def refresh(self) -> None:
        """Fetch the calendar when that is due: seldom while it is good. Never raises."""
        now = time.time()
        if now - self.at < (EVERY if self.known else AGAIN) or now - self.tried < AGAIN:
            return
        self.tried = now
        try:
            text = self.fetch(CALENDAR)
            self.events, self.at = read(text), now
            if self.path:
                self.path.parent.mkdir(exist_ok=True)
                self.path.write_text(json.dumps({"at": now, "text": text}), encoding="utf-8")
        except Exception as e:  # the internet, the site, the disk: trading goes on without it
            log.warning("Could not fetch the economic calendar (%s)", type(e).__name__)

    def near(self, minutes: float, currencies: tuple[str, ...] = ("USD",)) -> Event | None:
        """A release that moves these currencies a lot, at most this many minutes away."""
        now = time.time()
        if not self.known or minutes <= 0:
            return None
        return next((e for e in self.events if e.impact == "High" and e.currency in currencies
                     and abs(e.at - now) <= minutes * 60), None)

    def coming(self, hours: float = 72, currencies: tuple[str, ...] = ("USD",)) -> list[Event]:
        now = time.time()
        return [e for e in self.events if e.impact in ("High", "Medium") and e.currency in currencies
                and now - 3600 <= e.at <= now + hours * 3600] if self.known else []

    def headlines(self, query: str, most: int = 4) -> list[str]:
        """The newest headlines about something. An empty list if they cannot be had."""
        kept = self.heads.get(query)
        if kept and time.time() - kept[0] < HEADLINES_SECONDS:
            return kept[1]
        try:
            found = titles(self.fetch(HEADLINES, q=f"{query} when:1d", hl="en-GB", gl="GB", ceid="GB:en"), most)
        except Exception as e:
            log.warning("Could not fetch headlines (%s)", type(e).__name__)
            found = []
        self.heads[query] = (time.time(), found)
        return found
