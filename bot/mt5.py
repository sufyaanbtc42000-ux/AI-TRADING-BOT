"""The MetaTrader 5 mode: five styles trade gold and the crypto pairs that moved most,
on the account MetaTrader is signed in to. Switches and settings are set from Telegram.

MetaTrader keeps the positions, each with its stop-loss, so they stay protected while
this PC is off. The bot's own ledger only holds the switches, the settings, the risk limits
and which candle each style has already acted on."""

import dataclasses
import faulthandler
import hashlib
import json
import logging
import math
import os
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal

from .config import Config
from .judge import debate
from .mt5test import (FAST, HIGHER, HIGHER_BARS, LATE_ENTRY, MOVERS, MOVERS_SECONDS, SECONDS, SLIGHT, TIGHT, Lock, biggest,
                      longer_trend, trailed)
from .settings import AGGRESSIVE, SETTINGS, Settings
from .store import Store
from .strategy import atr
from .styles import AHEAD, SETTLED, STYLES, SWING, Style, enough, leave, long_views, needed, setup, view_record
from .telegram import Message, Telegram
from .terminal import BAD_FILLING, DONE, FILLINGS, MARKET_CLOSED, PARTIAL, UNCLEAR
from .terminal import Account, Mt5Error, Position, Symbol

log = logging.getLogger(__name__)
MAGIC = 5152000  # a position's "magic number" tells whose it is: this plus the style's place
OUTAGE_SECONDS = 300
NEARLY = 1.5  # a limit broken by less than this factor is put to the owner as a question
ASK_SECONDS = 600
SCAN_SECONDS = 600  # how often the window shows what each style is doing
DRAWDOWN = "maximum drawdown reached"
PAUSED = "paused by you"
OFFLINE_SECONDS = 300  # a broker connection that drops for less than this is not worth a message
MOMENT = 1.0  # seconds before asking MetaTrader the same thing again
STUCK_SECONDS = 1800
EXTRAS = ("ask", "judge", "trail", "news")  # switches that are not about what is traded
STRONG = 3  # points in the argument about a trade from which its case counts as strong
STEP = 0.1  # a stop that follows at every look at the price moves on by this share of the first stop distance
CONFIRM = 600  # seconds for which a typed yes still answers what the bot asked back about a setting
OVER = (0.0, "")  # such a question that is closed: a yes or no typed after it answers nothing
AGAIN = "Something has changed since that question was asked, so here it is as it stands now.\n"
OLD = f"That question was asked more than {CONFIRM // 60} minutes ago, so here it is as it stands now.\n"
EARLY = ("That yes was sent before my question, so it is no answer to it. To make the change, press the button "
         "under the question, or send yes again.")
ASKED = "put to you as a question"
OFFLINE_THEN = "MetaTrader had no connection to the broker"
LOCKED = "no program may trade on this account"
ROOM = "the open trades use up the risk the account may carry"
EMPTY = "there is no money in the account"
SHORT = "MetaTrader has too few candles"
OFFLINE = (
    "MetaTrader 5 has had no connection to the broker for 5 minutes, so the bot cannot trade. Open trades keep "
    "their stop-loss at the broker. Look at the bottom right corner of MetaTrader 5:\n"
    '"No connection": the internet of this PC, or the broker\'s server, which may be closed for a while at a '
    "weekend. It comes back by itself.\n"
    '"Invalid account" or "Authorization failed": the broker no longer accepts this account. A demo account '
    "runs out when it is not used for some weeks. Sign in again in MetaTrader 5 with File, Login to Trade "
    "Account, or open a new demo account with the broker. The bot goes on by itself once MetaTrader is connected."
)
SIZING_BARS = 100  # candles that are enough to say how far a stop-loss would be now
HELP = """Commands:
/menu - buttons for all of this
/status - account, open trades, and what each style is looking for
/why - what became of each signal, and what holds the bot back
/outlook - the big picture of each symbol, from daily candles
/news - news that is due for the dollar, and headlines
/settings - trade sizes, risk limits and the trailing stop
/sizes - what a gold trade would be right now, for each style
/profit - results per style
/daily - results per day
/trades - the last ten trades
/close NAME - close open trades at once: a symbol, gold, crypto, a style, a trade's number, or all
/be NUMBER - move a trade's stop-loss to its entry price
/lessons - what the backtest on your broker's prices showed
/backtest - run that backtest again now (it also runs by itself every week)
/switches - buttons to turn things on and off
/on NAME, /off NAME - NAME is nitro, moderate, sniper, ema, swing, gold, crypto, a symbol such as BTCUSD, or all
/off ask - never ask about setups that nearly fit
/off judge - take every setup without an argument about it
/off trail - never move a stop-loss
/off news - open trades around big news as well
/set NAME VALUE - change a setting by typing, such as /set gold_lots 0.1
/pause, /resume - stop or allow all new trades
/yes N, /no N - answer question N
Switching something off stops new trades only. Open trades keep their stop-loss."""
# A command that begins with "~" changes the message its button is under, instead of adding one.
MENU = [
    [("Status", "~status"), ("Why no trade?", "~why"), ("Outlook", "~outlook")],
    [("Profit", "~profit"), ("Daily", "~daily"), ("Trades", "~trades")],
    [("Lessons", "~lessons"), ("News", "~news"), ("Settings", "~settings")],
    [("Switches", "~switches"), ("Pause", "~pause"), ("Resume", "~resume")],
]
BACK = [[("« Menu", "~menu")]]
PHONE_MENU = {
    "menu": "All buttons", "status": "Account and open trades", "why": "Why it did or did not trade",
    "outlook": "The big picture", "news": "News that is due", "settings": "Lot sizes and risk limits",
    "profit": "Results per style", "daily": "Results per day", "trades": "The last ten trades",
    "lessons": "What the backtest showed", "switches": "Turn things on and off", "close": "Close a trade",
    "pause": "No new trades", "resume": "Allow new trades", "help": "All commands",
}
VERBS = {*PHONE_MENU, "start", "sizes", "be", "backtest", "yes", "no", "on", "off", "set", "mode"}
# What to do about a reason that /why lists.
HINTS = {
    "left by the judge": "The judge left what lost money in the backtest on your broker's prices: /lessons",
    ASKED: "A question lapses when it is not answered in time. /off ask stops them, and such setups are then left.",
    "the smallest trade the broker allows would risk too much":
        "The broker's smallest trade was too big for what one trade may lose: /sizes shows it, /settings changes it.",
    ROOM: "More room for open trades: /settings",
    EMPTY: "/status shows which account MetaTrader is signed in to.",
    SHORT: 'Too few candles: scroll that chart back in MetaTrader 5 to load more, or raise "Max. bars in chart" '
           "there, under Tools, Options, Charts, and restart it.",
    "big news was near": "No trade is opened around big news for the dollar: /news. To trade through it: /off news",
    "real account without your yes": "A real account needs I_ACCEPT_LIVE_TRADING_RISK=yes in .env, and a restart.",
    "MetaTrader did not let the bot trade": 'Turn on the "Algo Trading" button in MetaTrader 5.',
    OFFLINE_THEN: "The line to the broker was down when the setup came. Short drops come back by themselves, and "
                  "after 5 minutes without it the bot says what to look at.",
    LOCKED: 'The "Algo Trading" button is on, and still MetaTrader lets no program trade on this account. It may be '
            "signed in with the read-only (investor) password, or the broker may not allow it there.",
    "paused by you": "To continue: /resume",
    "maximum drawdown reached": "To continue: /resume",
    "switched off": "To switch it on again: /switches",
    "the market is closed": "Gold does not trade at weekends, and pauses for an hour each night.",
    "daily loss limit": "The loss limit for the day was reached. It counts afresh at 00:00 UTC, and /settings changes it.",
    "it nearly fitted, and asking is switched off": "Setups that nearly fit are left while asking is off: /on ask",
    "the judge would have asked you, and asking is switched off":
        "Setups that nearly fit are left while asking is off: /on ask",
    "another trade was open on that symbol":
        "This account holds one position per symbol, so a symbol that is taken is not traded a second time.",
    "the spread is too wide": "The broker's spread was too wide for the stop distance: max_spread in config.toml.",
    "not enough free margin": "A trade may use at most half of the free margin. A smaller size needs less: /settings",
}


def magic(style: Style) -> int:
    return MAGIC + list(STYLES).index(style.name) + 1


def percent(part: int, whole: int) -> str:
    """A share in whole per cent, which says "100%" and "0%" only where it is so."""
    if part in (0, whole):
        return "100%" if part else "0%"
    return f"{min(max(round(100 * part / whole), 1), 99)}%"


def fit(info: Symbol, lots: float) -> float:
    """A size, rounded down to what the broker's steps allow, and no more than its biggest trade."""
    step = info.volume_step or info.volume_min
    return round(min(math.floor(lots / step + 1e-9) * step, info.volume_max), 8)


def stop_of(pos: Position) -> float:
    """A trade's stop-loss as a price to compare with: one that has none is endlessly far away,
    which for a trade sold short is not 0."""
    return pos.sl if pos.sl else -pos.side * math.inf


def exact(price: float, info: Symbol | None = None) -> str:
    """A price as its symbol has it: to the symbol's digits, without the zeros at the end. Six
    digits, which is all that `g` alone shows, are the whole dollars of a price above 100,000.
    Without its symbol, ten digits, and written out: no power of ten."""
    if info is None:
        return format(Decimal(f"{price:.10g}"), "f")
    text = f"{price:.{info.digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def minute() -> int:
    """The minute it is, counted from 1970: the date on a question about a setting."""
    return int(time.time() // 60)


def counts(note: dict, first: list, side: int) -> bool:
    """Whether the candle a trade began in may move its stop-loss: only if the price went
    further in it after the trade was opened than it had before. That is not known, so no,
    for a trade whose order this program did not see through."""
    if "before" not in note or "bar" not in note:
        return False
    if first[0] != note["bar"]:
        return first[0] > note["bar"]  # a later candle, which the trade has seen all of
    return ((first[2] if side > 0 else first[3]) - note["before"]) * side > 0


def watch_over(seconds: float) -> None:
    """End the whole program unless this is called again in time: it then hangs in a call that
    MetaTrader never answers. start-mt5.bat starts it again."""
    faulthandler.dump_traceback_later(seconds, exit=True, file=sys.__stderr__)


class Mt5Bot:
    def __init__(self, cfg: Config, store: Store, terminal, telegram: Telegram, study=None, news=None):
        self.cfg, self.m, self.study, self.news = cfg, cfg.mt5, study, news
        self.store, self.terminal, self.telegram = store, terminal, telegram
        # What the owner changed from Telegram, over what config.toml says.
        self.s = Settings(store, lambda: (self.m, self.cfg.risk))
        self.names: dict[str, Symbol] = {}  # the broker's symbols by the name in config.toml
        self.movers: list[str] = []
        self.movers_at = 0.0
        self.offset: int | None = None  # the next Telegram update to read
        self.down_since: float | None = None
        self.account: Account | None = None
        self.blocked = ""  # why this account may not be traded at all
        self.questions: dict[int, tuple] = {}  # nearly-right setups waiting for a yes or no
        self.asked = int(store.number("asked"))  # goes on after a restart: old buttons stay harmless
        self.scan_at = 0.0
        self.sent = False  # an order went out during the last _enter
        self.movers_tries = 0
        self.offline_since: float | None = None
        self.arguments: list[str] = []  # the last debates, for /why
        self.short: set[tuple[str, str]] = set()  # style and symbol that MetaTrader has too few candles for
        self.live: dict[str, tuple[int, int, float]] | None = None  # each style's own record
        self.curious = False  # the owner asked for a backtest and waits for its result
        self.pending: tuple[float, str] | None = None  # a change the bot asked back about, and until when

        def kept(key: str):
            try:
                return json.loads(store.get(key) or "null")
            except ValueError:
                return None

        # What became of each signal, for /why, and of today's setups, for the daily report. A record
        # that cannot be read is begun anew: None for the day's, which is then not reported.
        tally, ends = kept("tally"), kept("ends")
        self.tally: dict = tally if isinstance(tally, dict) else {}
        self.ends: dict | None = ends if isinstance(ends, dict) and all(type(n) is int for n in ends.values()) else None
        self.tallied = False  # these two have changed since they were saved

    # Loop ---------------------------------------------------------------

    def run(self) -> None:
        if self.telegram.configured:
            try:  # the list behind the "Menu" button in the chat
                self.telegram.call("setMyCommands", commands=[
                    {"command": name, "description": text} for name, text in PHONE_MENU.items()
                ])
            except Exception as e:
                log.warning("Could not set the Telegram menu (%s)", type(e).__name__)
        while True:
            started = time.monotonic()
            watch_over(STUCK_SECONDS + self.m.poll_seconds)
            try:
                self.tick()
                self.telegram.forget("error")
            except Mt5Error as e:
                self._outage(e)
            except Exception as e:  # a bad round must not end the bot
                log.exception("Error in this round")
                self.telegram.send_once("error", f"Error: {type(e).__name__}: {str(e)[:300]}")
            self.telegram.flush()
            time.sleep(max(1.0, self.m.poll_seconds - (time.monotonic() - started)))

    def _outage(self, error: Exception) -> None:
        log.warning("%s", error)
        self.down_since = self.down_since or time.monotonic()
        if time.monotonic() - self.down_since >= OUTAGE_SECONDS:
            self.telegram.send_once(
                "outage", f"MetaTrader 5 has not answered for 5 minutes: {str(error)[:300]}\n"
                "Open trades keep their stop-loss with the broker."
            )

    def tick(self) -> None:
        self.listen()
        try:
            self._round()
        finally:
            if self.tallied:
                self.tallied = False
                self.store.set(tally=json.dumps(self.tally), ends=json.dumps(self.ends))

    def _round(self) -> None:
        self.account = account = self.terminal.account()
        self._same_account(account)
        if self.news and self.m.news_minutes and not self.off("news"):
            self.news.refresh()
            if self.news.known:
                self.telegram.forget("calendar")
            else:
                self.telegram.send_once(
                    "calendar", "This week's calendar of economic news could not be fetched, so for now the bot "
                    "opens trades around big news as well. It keeps trying. /news", 24 * 3600,
                )
        self._learn(account)  # before anything is traded, also in the first round
        self._connection(account.connected)
        if account.connected and not account.trade_allowed:
            self.telegram.send_once("locked" if account.locked else "algo", (
                'MetaTrader 5 does not let the bot trade on this account, although its "Algo Trading" button is on. '
                "It may be signed in with the read-only (investor) password, or the broker may not allow programs "
                "to trade there." if account.locked else
                'MetaTrader 5 does not let the bot trade. Turn on the "Algo Trading" button in its toolbar.'
            ) + " Open trades keep their stop-loss.")
        elif account.connected:
            self.telegram.forget("algo")
            self.telegram.forget("locked")
        positions = [p for p in self.terminal.positions() if self._style(p)]
        self._report_closed(positions)
        self._limits(account)
        if not self.names or time.monotonic() >= self.movers_at:
            self._find_symbols()
        if time.monotonic() >= self.movers_at:
            self._pick_movers()
        # A symbol that a style no longer keeps to is not waited for.
        self.short &= {(style.name, n) for style in STYLES.values() for n in self._own(style)}
        held = {p.symbol for p in positions}
        wanted = [self.names[self.m.gold].name] if self.m.gold in self.names else []
        wanted += [n for style in STYLES.values() for n in self._own(style)]
        for symbol in dict.fromkeys([*held, *wanted, *self.movers]):
            try:
                self._trade(symbol, positions, account)
                self.telegram.forget(f"symbol:{symbol}")
            except Mt5Error as e:
                log.warning("%s", e)
                self.telegram.send_once(f"symbol:{symbol}", f"{symbol}: {str(e)[:300]}", 3600 * 6)
        self._report_closed([p for p in self.terminal.positions() if self._style(p)])
        # Only a round that got through everything counts as MetaTrader working.
        if self.down_since and time.monotonic() - self.down_since >= OUTAGE_SECONDS:
            self.telegram.send("MetaTrader 5 answers again.")
        self.down_since = None
        self.telegram.forget("outage")
        if time.monotonic() >= self.scan_at:  # a sign of life in the window
            self.scan_at = time.monotonic() + SCAN_SECONDS
            log.info("Scan done. %s", self.status(switches=False).replace("\n", "\n    "))

    def _connection(self, up: bool) -> None:
        """Short drops are normal and only go to the log."""
        now = time.monotonic()
        if up:
            if self.offline_since is not None:
                minutes = (now - self.offline_since) / 60
                log.info("MetaTrader 5 is connected to the broker again after %.0f min", minutes)
                if now - self.offline_since >= OFFLINE_SECONDS:
                    self.telegram.send(f"MetaTrader 5 is connected to the broker again, after {minutes:.0f} minutes.")
                self.telegram.forget("offline")
            self.offline_since = None
            return
        if self.offline_since is None:
            self.offline_since = now
            log.warning("MetaTrader 5 has lost its connection to the broker")
        elif now - self.offline_since >= OFFLINE_SECONDS:
            self.telegram.send_once("offline", OFFLINE)

    def _learn(self, account: Account) -> None:
        """Pick up new lessons from the backtest, and have it run again when they are old."""
        if not self.study:
            return

        def verdicts():
            known = self.study.known.get(account.server)
            return known and ({k: (v.grade, v.trail_helps) for k, v in known.lessons.items()}, set(known.missing))

        before = verdicts()
        if self.study.load() and self.study.tried and account.server in self.study.known:
            if self.curious or verdicts() != before:
                self.telegram.send(f"The backtest is done.\n{self.lessons()}")
            self.curious = False
        if self.study.failed():
            self.telegram.send_once(
                "study", "The backtest did not finish. The bot goes on with what it knew and tries again "
                "later. To see why, run: .venv\\Scripts\\python -m bot mt5-backtest", 24 * 3600,
            )
        if account.connected and not self.study.running and self.study.due(account.server):
            if self._start_study(account.server) and account.server not in self.study.known and not self.off("judge"):
                until = "opens no trades" if self.off("ask") else "asks you before each trade"
                self.telegram.send_once(
                    f"untested:{account.server}", "This version of the bot has not tested the styles on the prices of "
                    f"{account.server} yet. A test runs now in the background, for up to half an hour. Until it is "
                    f"done the bot {until}.",
                    24 * 3600,
                )

    def _start_study(self, server: str) -> bool:
        try:
            self.study.start(server)
        except OSError as e:
            self.telegram.send_once("study", f"The backtest could not be started: {e}", 24 * 3600)
            return False
        log.info("Testing the styles on the broker's past prices, in the background")
        return True

    def _same_account(self, account: Account) -> None:
        """MetaTrader may be signed in to another account than last time, or than at the
        start. Limits and records belong to one account, and real money needs a yes."""
        name, before = f"{account.login}@{account.server}", self.store.get("account")
        if before != name:
            # The drawdown was the other account's. A pause is the owner's and stays.
            halted = PAUSED if self.store.get("paused") or self.store.get("halted") == PAUSED else ""
            self.questions.clear()
            self.pending = self.pending and (self.pending[0], "")  # what was asked about a setting was asked there
            self.telegram.sent_at.clear()  # what was said about the other account may be news here
            if before:
                self.telegram.send(
                    f"MetaTrader 5 is now signed in to {'REAL' if account.real else 'demo'} account "
                    f"{account.login} on {account.server}. The risk limits count afresh from here."
                    + (" New trades stay off until you send /resume." if halted else "")
                )
            self.store.set(account=name, day="", loss_day="", peak="0.0", halted=halted, tickets="{}",
                           notes="{}", closes="{}", tally="{}")
            self.store.clear("losses:", "cool:")
            self.live, self.tally = None, {}
            undone = self.s.reset() if before else {}  # sizes and limits were chosen for the other account
            if undone:
                self.telegram.send(
                    "The settings that were changed for the other account are back to those in config.toml: "
                    f"{', '.join(SETTINGS[n].title.lower() for n in undone)}. /settings"
                )
            # Another broker has its own names for the symbols, and its own smallest sizes.
            self.names, self.movers, self.movers_at, self.movers_tries = {}, [], 0.0, 0
        demo = not account.real and not account.contest
        if self.store.get("preset") == name != self.store.get("preset_size"):
            # An account that an earlier version of this program gave those settings, and that still
            # has them as they were, gets what has been added to them since. Once as well.
            self.store.set(preset_size=name)
            as_given = all(self.s.get(n) == value for n, value in AGGRESSIVE.items() if n != "size")
            if self.m.demo_preset == "aggressive" and demo and as_given and "size" not in self.s.changed():
                self.s.set("size", AGGRESSIVE["size"])
                self.telegram.send(Message(
                    "New in the Aggressive gold settings that this demo account runs with: "
                    f"{SETTINGS['size'].title.lower()} {self.s.show('size')}{self._worth('size', self.s.get('size'))}. "
                    "The sizes chosen for gold stay the most a gold trade can be. No real money is at risk here, "
                    "and /settings changes it back.",
                    [[("Settings", "settings"), ("What a gold trade would be now", "sizes")]],
                ))
        if self.store.get("preset") != name:
            # Once for each account. What the owner has already chosen there is left as it is.
            self.store.set(preset=name, preset_size=name)
            if self.m.demo_preset == "aggressive" and demo and not self.s.changed():
                for setting, value in AGGRESSIVE.items():
                    self.s.set(setting, value)
                self.telegram.send(Message(
                    "This is a demo account, so the bot starts with the Aggressive gold settings: "
                    + ", ".join(f"{SETTINGS[n].title.lower()} {self.s.show(n)}" for n in AGGRESSIVE)
                    + f". {self._evidence()}{self._unfollowed()} No real "
                    'money is at risk here. "As in config.toml" under /settings takes all of it back. On a real '
                    "account the bot never raises anything by itself.",
                    [[("Settings", "settings"), ("What a gold trade would be now", "sizes")]],
                ))
            if before == name:
                # An earlier version of this program traded on this account, with four styles. Real
                # money is not traded by a style that its owner has not heard of.
                if account.real:
                    self.store.set(**{"off:swing": "1"})
                self.telegram.send(
                    f"New in this version: SWING, {SWING.about}. " + (
                        "On this real account it starts switched off, and /on swing switches it on."
                        if account.real else "It is on like the other styles, and /off swing switches it off."))
        accepted = os.getenv("I_ACCEPT_LIVE_TRADING_RISK", "").strip().lower() == "yes"
        self.blocked = "" if accepted or not account.real else "real account without your yes"
        if self.blocked:
            self.telegram.send_once(
                "real", "MetaTrader 5 is signed in to a REAL account. No new trades until .env "
                "contains I_ACCEPT_LIVE_TRADING_RISK=yes and the bot is started again."
            )
        else:
            self.telegram.forget("real")
        own = account.equity - account.credit
        if account.credit > 0 and own > 0:
            self.telegram.send_once(
                f"credit:{name}", f"{account.credit:,.2f} {account.currency} of this account is the broker's credit, "
                f"not your money: your own part is {own:,.2f}. The risk limits count on the whole "
                f"{account.equity:,.2f}, so a loss weighs about {account.equity / own:.1f} times as much on your own "
                "money. Ask the broker what happens to the credit when you lose or withdraw.", 30 * 86400,
            )

    # Symbols -------------------------------------------------------------

    def _find_symbols(self) -> None:
        """Brokers add their own endings, such as XAUUSD.s or BTCUSD-ECN. Done again every
        few hours, because they also change the smallest sizes, or stop trading for a while."""
        listed = {s.name: s for s in self.terminal.symbols()}
        offered = [s for s in listed.values() if s.tradable]
        own = [n for style in STYLES.values() for n in style.only if n != "gold"]
        before, self.names = self.names, {}
        for want in dict.fromkeys([self.m.gold, *self.m.crypto, *own]):
            if want in before and before[want].name in listed:
                self.names[want] = listed[before[want].name]
                continue
            # An ending such as ".s", "-ECN", "+" or "m" is the same product. More letters
            # or digits, as in XAUUSD247, make another one.
            fits = [
                s for s in offered
                if s.name.upper().startswith(want.upper())
                and (not (rest := s.name[len(want):]) or not rest[0].isalnum() or (len(rest) == 1 and rest.isalpha()))
            ]
            if fits:
                self.names[want] = min(fits, key=lambda s: len(s.name))
        if self.m.gold not in self.names:
            self.telegram.send_once("nogold", f"Your broker offers no symbol named {self.m.gold}.")

    def _own(self, style: Style) -> list[str]:
        """The broker's names of the symbols a style keeps to."""
        wants = [self.m.gold if n == "gold" else n for n in style.only]
        return [self.names[w].name for w in wants if w in self.names]

    def _universe(self, style: Style) -> list[str]:
        """Where a style looks for trades: its own symbols, or gold and the biggest movers."""
        gold = self.names.get(self.m.gold)
        return self._own(style) if style.only else [*([gold.name] if gold else []), *self.movers]

    def _symbol(self, name: str) -> Symbol | None:
        return next((s for s in self.names.values() if s.name == name), None)

    def _pick_movers(self) -> None:
        """The crypto pairs that moved most, up or down, over the last 24 hours."""
        moves, missing = {}, 0
        for want in self.m.crypto:
            symbol = self.names.get(want)
            if not symbol:
                continue
            try:
                self.terminal.watch(symbol.name)
                bars = self.terminal.bars(symbol.name, "1h", 25)
            except Mt5Error as e:
                log.warning("%s", e)
                bars = []
            if len(bars) >= 25 and bars[0][4] > 0:
                moves[symbol.name] = bars[-1][4] / bars[0][4] - 1
            else:
                missing += 1  # MetaTrader may still be fetching this coin's history
        self.movers_tries += 1
        if missing and (not moves or self.movers_tries < 20):
            return  # not all coins can be ranked yet: keep the list and look again next round
        self.movers_tries = 0
        best = biggest(moves, self.m.movers)
        self.movers_at = time.monotonic() + MOVERS_SECONDS
        if best != self.movers:
            self.movers = best
            listed = ", ".join(f"{name} {moves[name]:+.1%}" for name in best) or "none"
            self.telegram.send(f"Biggest crypto movers of the last 24 hours: {listed}")

    # Switches ------------------------------------------------------------

    def off(self, name: str) -> bool:
        return self.store.get(f"off:{name.lower()}") == "1"

    def _allowed(self, style: Style, symbol: str) -> str:
        """Why this style may not open a trade on this symbol now, or an empty string."""
        gold = self.names.get(self.m.gold)
        group = "gold" if gold and gold.name == symbol else "crypto"
        if self.blocked:
            return self.blocked
        if self.store.get("halted"):
            return self.store.get("halted")
        if self.store.get("loss_day") == self._today():
            return "daily loss limit"
        if self.off(style.name) or self.off(group) or self.off(symbol):
            return "switched off"
        until = self.store.number(f"cool:{style.name}:{symbol}")
        if until > time.time():
            return f"resting after losses until {self._when(int(until))} UTC"
        if style.only:
            if symbol not in self._own(style):
                return "not one of its symbols"
            return SHORT if (style.name, symbol) in self.short else ""
        if group == "crypto" and symbol not in self.movers:
            return "no longer among the biggest movers"
        return ""

    def listen(self) -> None:
        """Read commands from Telegram. Only the chat in .env may give them."""
        if not self.telegram.configured:
            return
        try:
            first = self.offset is None
            reply = self.telegram.call(
                "getUpdates", offset=-1 if first else self.offset, timeout=0,
                allowed_updates=["message", "callback_query"],
            )
            if not reply.get("ok"):
                raise ValueError("refused")
            updates = reply.get("result") or []
        except Exception as e:  # Telegram must never hold up trading
            log.warning("Could not read Telegram commands (%s)", type(e).__name__)
            return
        if first:  # what was typed while the bot was off is not carried out late
            self.offset = updates[-1]["update_id"] + 1 if updates else 0
            return
        early = False  # whether a question about a setting has been asked while reading these messages
        for update in updates:
            self.offset = update["update_id"] + 1
            pressed = update.get("callback_query") or {}
            message = pressed.get("message") or update.get("message") or {}
            if str((message.get("chat") or {}).get("id")) != self.telegram.chat_id:
                continue
            data = str(pressed.get("data") or "")
            text = "/" + data.lstrip("~") if pressed else str(message.get("text") or "").strip()
            edit = message.get("message_id") if data.startswith("~") else None
            if pressed:
                try:  # stops the button's waiting sign
                    self.telegram.call("answerCallbackQuery", callback_query_id=pressed.get("id"))
                except Exception as e:
                    log.warning("Could not answer a button (%s)", type(e).__name__)
            if not text:
                self._gone_on()  # a picture or a sticker
                continue
            if not text.startswith("/"):
                said = text.lower().split()
                if said[0] not in VERBS or not self._fits(said[0], said[1:]):
                    unchanged = "Nothing was changed. " if self._gone_on() else ""
                    self.telegram.send(Message(
                        f"{unchanged}I only know the commands below. Press one, or send /help.", MENU))
                    continue
                text = "/" + text  # the stroke may be left out
            try:
                before = self.pending
                reply = self.command(text, early)
                # What else was read with this message was sent before the owner could see a question asked now.
                early = early or bool(self.pending and self.pending[1] and self.pending != before)
                if edit:
                    reply = Message(reply, getattr(reply, "buttons", None) or BACK, edit)
                self.telegram.send(reply)
            except Exception as e:
                log.exception("Command failed")
                self.telegram.send(f"That did not work: {type(e).__name__}: {str(e)[:200]}")

    def _fits(self, verb: str, names: list[str]) -> bool:
        """Whether a message without the stroke is this command, and not a sentence that only
        begins with its word: every further word has to be one that the command knows."""
        if verb in ("yes", "no", "be"):
            return len(names) <= 1 and all(n.isdecimal() for n in names)
        if verb == "close":
            return True  # it closes nothing for words that it does not know
        if verb in ("on", "off"):
            return bool(names) and (names == ["all"] or not set(names) - self._switchable())
        if verb == "set":
            return names[:1] in ([], *([n] for n in SETTINGS)) and names[2:] in ([], ["yes"])
        if verb == "mode":
            return names[:1] in ([], ["aggressive"], ["config"]) and names[1:] in ([], ["yes"])
        if verb == "why":
            return names in ([], ["new"])
        return not names

    def _switchable(self) -> set[str]:
        return {*STYLES, "gold", "crypto", *EXTRAS} | {s.name.lower() for s in self.names.values()}

    def _confirm(self, text: str, yes: str, command: str) -> Message:
        """Ask the owner back before a change that can lose more money. The button carries the
        change itself, and a mark: for the account, for what the question was asked about, and
        for the minute it was asked in. A typed yes stands for a press of that button, and
        counts only while nothing else has been said since."""
        marked = f"{command} {self._tag()}{self._asked(command)}{minute():x}"
        self.pending = (time.monotonic() + CONFIRM, f"/{marked}")
        return Message(text, [[(yes, f"~{marked}"), ("No", "~settings")]])

    def _tag(self) -> str:
        """A mark for the account, carried by the button under a question about a setting: a yes
        to what was asked on one account changes nothing on another."""
        return "@" + hashlib.blake2s((self.store.get("account") or "").encode(), digest_size=3).hexdigest()

    def _asked(self, command: str) -> str:
        """A mark for what a question about a setting is asked about: the settings and the
        switches as they are, config.toml, what Aggressive gold sets, whether a backtest is
        kept, and, for going back to config.toml, which settings that would raise as the account
        and the prices stand: the question lists those. The Yes button carries it after the mark
        for the account: a yes counts for the question as it was asked."""
        back = {n: self.s.default(n) for n in self.s.changed()} if command.startswith("mode config") else {}
        world = [[self.store.get(f"set:{name}") for name in SETTINGS], repr(self.m), repr(self.cfg.risk),
                 sorted(AGGRESSIVE.items()), sorted(name for name in self._switchable() if self.off(name)),
                 bool(self.study), self._more(back)]
        return hashlib.blake2s(repr(world).encode(), digest_size=2).hexdigest()

    def _gone_on(self) -> bool:
        """The owner said something that is no command. A question about a setting is closed
        by it. Returns whether one was waiting for its answer, in time or not."""
        asked, self.pending = self.pending, self.pending and (self.pending[0], "")
        return bool(asked and asked[1])

    def _plain(self, asked: tuple[float, str], verb: str, early: bool = False) -> str:
        """A yes or no without a number, after a question about a setting. It is for that
        question or for nothing: never for a trade, which has its own buttons and numbers. It
        stays so while that question is less than ten minutes old and has no answer, and after
        that until the owner sends another command. A yes that was `early`, sent before the
        question could be read, is no answer to it: the question waits for another."""
        now = time.monotonic()
        trade = (" For a trade, press the button under its question, or send "
                 f"/{verb} and its number.") if any(q[0] > now for q in self.questions.values()) else ""
        if asked[1] and asked[0] > now:
            if trade:
                self.pending = asked
                return "Which one? For the setting, press the button under it." + trade
            if early and verb == "yes":
                self.pending = asked
                return EARLY
            reply = self.command(asked[1]) if verb == "yes" else self.panel("Nothing was changed.")
            if not (self.pending and self.pending[1]):  # unless the yes was out of date, and it was asked anew
                self.pending = OVER
            return reply
        self.pending = (asked[0], "")
        if asked[1]:
            return (f"My question about that setting has lapsed after {CONFIRM // 60} minutes: nothing was changed. "
                    "To change it, start again from /settings." + trade)
        return "My question about that setting is closed, so this changes nothing." + trade

    def command(self, text: str, early: bool = False) -> str:
        """What the bot answers to a command, and does for it. `early` says that the message was
        read together with an earlier one that made the bot ask about a setting."""
        words = text.strip().lstrip("/").split()
        if not words:
            self._gone_on()
            return HELP
        verb, names = words[0].lower().split("@")[0], [w.lower() for w in words[1:]]
        # Whatever comes now, the owner has gone on: a question about a setting takes no typed yes
        # any more. Until its ten minutes are over it is kept as closed, so that a plain yes is not
        # taken for a trade either while the owner may still mean the setting.
        asked = self.pending
        self.pending = (asked[0], "") if asked and asked[0] > time.monotonic() else None
        if verb in ("set", "mode") and names[-2:-1] == ["yes"] and names[-1].startswith("@"):
            mark = names.pop()
            if mark[:7] != self._tag():
                self.pending = OVER  # a yes typed on top of that button is for nothing either
                return self.panel("That button was under a question about another account, so nothing was changed.")
            try:
                old = abs(minute() - int(mark[11:], 16)) > CONFIRM // 60
            except ValueError:
                old = True  # from a version of this program that did not date its questions
            if old or mark[7:11] != self._asked(" ".join([verb, *names])):
                # Asked too long ago, before another change, or by a version of this program that set
                # other values: the question would read otherwise now, so its yes does not count. What
                # needs no yes is done all the same, and what needs one is asked anew.
                reply = self.change(names[:2]) if verb == "set" else self.mode(names[:1])
                if self.pending and self.pending[1]:
                    return Message((OLD if old else AGAIN) + reply, reply.buttons)
                self.pending = OVER
                return reply
        if verb == "settings" and asked and asked[1]:
            self.pending = OVER  # the No under such a question: a yes or no typed on top of it is for nothing else
        if verb in ("menu", "start"):
            return Message("What would you like to see?", MENU)
        if verb == "status":
            return Message(self.status(), MENU)
        if verb == "profit":
            return self.profit()
        if verb == "daily":
            return self.daily()
        if verb == "trades":
            return self.trades()
        if verb == "lessons":
            return self.lessons()
        if verb == "why":
            if names == ["new"]:
                self.tally, self.tallied = {}, True
            return self.why()
        if verb == "outlook":
            return self.outlook()
        if verb == "news":
            return self.headlines()
        if verb == "settings":
            return self.panel()
        if verb in ("set", "mode"):
            reply = self.change(names) if verb == "set" else self.mode(names)
            if len(names) > (verb == "set") and not (self.pending and self.pending[1]):
                # /set NAME VALUE and /mode NAME try a change. Where that asked nothing, or was the
                # answer to its question, a yes or no typed on top of it is for nothing, and for no trade.
                self.pending = OVER
            return reply
        if verb == "sizes":
            return Message(self.sizes(), [[("« Settings", "~settings")]])
        if verb == "be":
            return self.even(names)
        if verb == "switches":
            return self.switchboard()
        if verb == "close":
            return self.close(names)
        if verb == "backtest":
            if not self.study or not self.account:
                return "Not available here."
            self.curious = True
            self.telegram.forget("study")  # so that a failure is told as well
            if self.study.running:
                return "The backtest is already running. The result follows."
            if not self._start_study(self.account.server):
                return "It could not be started."
            return "The backtest is running in the background. The result follows, in up to half an hour."
        if verb in ("yes", "no") and self._fits(verb, names):
            if not names and asked:
                return self._plain(asked, verb, early)
            return self.answer(names[0] if names else "", verb == "yes")
        if verb == "pause":
            self.store.set(paused="1", halted=self.store.get("halted") or PAUSED)
            return "No new trades. Open trades keep their stop-loss. To continue: /resume"
        if verb == "resume":
            if self.store.get("halted") == DRAWDOWN and self.account:
                self.store.set(peak=repr(self.account.equity))
            self.store.set(halted="", paused="")
            late = self.store.get("loss_day") == self._today()
            return "Resumed, but no new trades today: daily loss limit." if late else "New trades are on."
        if verb in ("on", "off") and names:
            known = self._switchable()
            if names == ["all"]:
                names = [*STYLES, "gold", "crypto", *(n for n in known - set(EXTRAS) if self.off(n))]
            unknown = [n for n in names if n not in known]
            if unknown:
                return f"I do not know {', '.join(unknown)}.\n{HELP}"
            self.store.set(**{f"off:{n}": "1" if verb == "off" else "" for n in names})
            if verb == "on":  # also ends a rest after losses
                self.store.clear(*(f"cool:{n}:" for n in names if n in STYLES))
            said = f"Switched {verb}: {', '.join(dict.fromkeys(names))}\n{self.switches()}"
            lots = self.s.get("gold_lots")
            if "judge" in names and lots and self.study:
                said += (f"\nYour size for gold, {lots:g} lots, now counts in full for every style, also for one "
                         "that has not made money in the backtest. /sizes" if verb == "off" else
                         f"\nYour size for gold, {lots:g} lots, counts in full again only for the styles that made "
                         "money on gold in the backtest. /sizes")
            return Message(said, self.switchboard().buttons)
        if verb == "help":
            return HELP
        # No command after all, such as "/yes." or "/yes please": like anything else that is said, it
        # closes a question about a setting, and a plain yes after it is for nothing.
        self.pending = asked
        return ("Nothing was changed.\n" if self._gone_on() else "") + HELP

    def switchboard(self) -> Message:
        """Every switch as a button that turns it over."""
        def button(name: str) -> tuple[str, str]:
            off = self.off(name)
            return f"{name}: {'OFF' if off else 'on'}", f"~{'on' if off else 'off'} {name}"

        rows = [[*map(button, list(STYLES)[:3])], [*map(button, list(STYLES)[3:])],
                [button("gold"), button("crypto")], [button(name) for name in EXTRAS], *BACK]
        return Message("Press one to turn it over.", rows)

    # Settings ------------------------------------------------------------

    def _worth(self, name: str, value: float, others: dict[str, float] | None = None) -> str:
        """What a value comes to as things stand: a share of the account in money, gold sized
        by risk in lots, and "the same" as the size it stands for. `others` are settings that
        change along with it."""
        a, others = self.account, others or {}
        if name == "gold_lots" and not value:
            sizes = self._gold_sizes({**others, "gold_lots": 0.0})
            most = max(sizes.values()) if sizes else 0.0
            return f" (up to {most:g} lots today)" if most else ""
        if name == "gold_lots_strong" and not value:
            usual = others.get("gold_lots", self.s.get("gold_lots"))
            by_risk = self._worth("gold_lots", usual, others).strip(" ()")
            return f" ({', '.join(filter(None, [self.s.show('gold_lots', usual), by_risk]))})"
        if name == "size":
            most = others.get("max_trade_risk", self.s.get("max_trade_risk"))
            shares = [min(getattr(self.m, f"risk_{style}") * value, most) for style in STYLES]
            span = f"{min(shares) * 100:.3g}%" + (f" to {max(shares) * 100:.3g}%" if max(shares) > min(shares) else "")
            return f" ({span} of the account on a trade)"
        return f" ({a.equity * value:,.2f} {a.currency} now)" if a and SETTINGS[name].kind == "share" else ""

    def panel(self, said: str = "") -> Message:
        """Every setting as a button that opens it."""
        changed = self.s.changed()
        lines = [*([said] if said else []), "Settings. Press one to change it.", (
            "Not as in config.toml: " + ", ".join(SETTINGS[n].title.lower() for n in changed) + ". That counts until "
            "you take it back, or MetaTrader is signed in to another account."
        ) if changed else "All are as in config.toml."]
        rows = [[(f"{s.title}: {self.s.show(s.name)}", f"~set {s.name}")] for s in SETTINGS.values()]
        rows += [[("Aggressive gold", "~mode aggressive"), ("As in config.toml", "~mode config")],
                 [("What a gold trade would be now", "~sizes")], *BACK]
        return Message("\n".join(lines), rows)

    def _more(self, changes: dict[str, float]) -> list[str]:
        """Which of these changes could lose more money than the settings do now. The two
        sizes for gold count together, by what a usual and a strong case would then trade."""
        more = {n for n, v in changes.items() if SETTINGS[n].riskier and SETTINGS[n].kind != "lots" and v > self.s.get(n)}
        return [n for n in SETTINGS if n in more | self._gold_more(changes)]

    def _gold_more(self, changes: dict[str, float]) -> set[str]:
        """The sizes for gold among these changes with which some gold trade could be bigger
        than it can be now. A usual case goes by the first size, and a strong case by the
        second where that one changes."""
        def asked() -> tuple[float, float]:  # the size of a usual case and of a strong one: 0 is a size by risk
            usual = self.s.get("gold_lots")
            return usual, (self.s.get("gold_lots_strong") or usual) if usual else 0.0

        now = asked()
        with self.s.suppose(changes):
            then = asked()
        own = changes.get("gold_lots_strong", self.s.get("gold_lots_strong")) != self.s.get("gold_lots_strong")
        sizes, names = None, set()
        for strong, (before, after) in enumerate(zip(now, then)):
            # A bigger size, or a size where the risk was a share of the account.
            grows = bool(after) and (not before or after > before)
            if before and not after:
                # Back to a size by risk: more where that is a bigger trade today, or where it cannot be said.
                sizes = sizes or (self._gold_sizes(), self._gold_sizes(changes))
                grows = None in sizes or any(sizes[1][key] > sizes[0][key] for key in sizes[0] if key[1] == bool(strong))
            if grows:
                names.add("gold_lots_strong" if strong and own else "gold_lots")
        return names

    def change(self, names: list[str]) -> str:
        """/set NAME shows a setting, /set NAME VALUE changes it: after a yes, where that can
        lose more money than before."""
        if not names or names[0] not in SETTINGS:
            return self.panel(f"I do not know the setting {names[0]}." if names else "")
        s = SETTINGS[names[0]]
        now = self.s.get(s.name)
        if len(names) == 1:
            lines = [f"{s.title}: {self.s.show(s.name)}{self._worth(s.name, now)}", s.about,
                     f"config.toml says: {self.s.show(s.name, self.s.default(s.name))}. "
                     f"To type a value of your own: /set {s.name} "
                     + {"switch": "on", "times": "2.5"}.get(s.kind, "0.07")]
            row = [(("* " if abs(c - now) < 1e-9 else "") + self.s.show(s.name, c), f"~set {s.name} {c:g}")
                   for c in s.choices]
            return Message("\n".join(lines), [row, [("« Settings", "~settings")]])
        try:
            value = self.s.read(s.name, names[1])
        except ValueError as e:
            return self.panel(f"{s.title} was not changed: {e}.")
        if self._more({s.name: value}) and names[2:] != ["yes"]:
            strong = self.s.get("gold_lots_strong") if s.name == "gold_lots" else 0.0
            also = "" if not strong or strong == value else (
                f" A strong case would be {strong:.2f} lots." if value else
                f" A strong case is {strong:.2f} lots now, and would be sized by risk as well.")
            return self._confirm(
                f"{s.title}: from {self.s.show(s.name, now)} to {self.s.show(s.name, value)}"
                f"{self._worth(s.name, value)}.{also}\nThat can lose more money than now. Change it?",
                "Yes, change it", f"set {s.name} {value:g} yes",
            )
        self.s.set(s.name, value)
        unfollowed = self._unfollowed() if value and s.name in ("trail_always", "trail_tight") else ""
        return self.panel(f"{s.title} is now: {self.s.show(s.name)}.{unfollowed}")

    def mode(self, names: list[str]) -> str:
        """Several settings at once: "aggressive" for gold in fixed sizes with wider limits,
        "config" for everything as config.toml has it."""
        if names[:1] == ["config"]:
            back = {n: self.s.default(n) for n in self.s.changed()}
            more = self._more(back)
            if more and names[1:] != ["yes"]:
                lines = ["As in config.toml would raise:"]
                # A size for a strong case is not in use while gold is sized by risk.
                unused = () if self.s.get("gold_lots") else ("gold_lots_strong",)
                now = {n: self.s.show("gold_lots", 0.0) if n in unused else self.s.show(n) for n in more}
                lines += [f"  {SETTINGS[n].title}: from {now[n]} to {self.s.show(n, back[n])}"
                          f"{self._worth(n, back[n], back)}" for n in more]
                lines.append("That can lose more money than now. Change it?")
                return self._confirm("\n".join(lines), "Yes, change them", "mode config yes")
            undone = self.s.reset()
            return self.panel("All settings are as in config.toml again." if undone else "")
        if names[:1] != ["aggressive"]:
            return self.panel()
        if names[1:] != ["yes"]:
            if all(self.s.get(name) == value for name, value in AGGRESSIVE.items()):
                return Message(f"Aggressive gold is on already.\n{self.sizes()}", self.panel().buttons)
            a = self.account
            lines = ["Aggressive gold would set:"]
            lines += [f"  {SETTINGS[n].title}: {self.s.show(n, v)}{self._worth(n, v, AGGRESSIVE)}"
                      for n, v in AGGRESSIVE.items()]
            lines.append(
                f"{self._evidence()} Every trade is cut whenever it could lose more than one trade may. "
                "Bigger sizes win and lose faster by the same factor, and in tests even the styles that made "
                "money have at some time fallen by 5 to 25 times what one trade risks. In the same tests a stop "
                "that follows the price cost the slower styles on gold between nothing and two thirds of what "
                "they made. /lessons shows how each did on your broker's past prices, with and without it."
            )
            if a and a.real:
                lines.append("This is a REAL account.")
            return self._confirm("\n".join(lines), "Yes, switch it on", "mode aggressive yes")
        for name, value in AGGRESSIVE.items():
            self.s.set(name, value)
        return Message(f"Aggressive gold is on.{self._unfollowed()}\n{self.sizes()}", self.panel().buttons)

    def _proven(self, style: Style, symbol: str) -> bool:
        """Whether the size the owner chose for gold counts in full for this style: only where
        the backtest on the broker's prices says that it made money there. Where no backtest
        is kept, or the argument about each trade is switched off, it does for every style."""
        if not self.study or self.off("judge"):
            return True
        lesson = self._lesson(style, symbol)
        return lesson is not None and lesson.grade == "works"

    def _unfollowed(self) -> str:
        """What to add where a trailing stop is said to be on while the switch keeps every stop
        where it is."""
        return (" Trailing stops are switched off (/off trail), so no stop-loss follows the price until you "
                "send /on trail.") if self.off("trail") else ""

    def _evidence(self) -> str:
        """Which styles a size chosen for gold counts for in full, as the switches stand."""
        if self.study and not self.off("judge"):
            return ("The sizes for gold count in full for the styles that made money on gold in the backtest "
                    "(/lessons). The others trade what their share of the account gives, or the broker's smallest "
                    "size.")
        return ("The argument about each trade is switched off (/off judge), so the sizes for gold count in full "
                "for every style." if self.study else
                "No backtest is kept here, so the sizes for gold count in full for every style.")

    def _share(self, style: Style) -> float:
        """The share of the account that a style risks on a trade: config.toml's, times the
        size the owner set."""
        return getattr(self.m, f"risk_{style.name}") * self.s.get("size")

    def _asks(self, style: Style, info: Symbol, per_lot: float, account: Account, strong: bool = False,
              proven: bool = True) -> float:
        """The size for gold that a style asks for, before any limit cuts it: the size the owner
        set, and for a style that is not `proven` there the smaller of that and what its share
        of the account gives. At least the broker's smallest trade. 0 where gold is sized by risk."""
        lots = self._gold_lots(info.name, strong)
        if not lots:
            return 0.0
        if not proven:
            lots = min(lots, account.equity * self._share(style) / per_lot)
        return max(fit(info, lots), info.volume_min)

    def _gold_lots(self, symbol: str, strong: bool = False) -> float:
        """The size the owner set for gold, or 0 for a size by risk."""
        gold = self.names.get(self.m.gold)
        lots = self.s.get("gold_lots") if gold and gold.name == symbol else 0.0
        return (self.s.get("gold_lots_strong") or lots) if lots and strong else lots

    def _size(self, style: Style, info: Symbol, per_lot: float, account: Account, room: float,
              strong: bool = False, proven: bool = True) -> tuple[float, str, str]:
        """How big a trade may be: lots, what to do about it ("take", "ask" or "skip"), and why.
        Gold takes the size the owner set, cut to what one trade may lose. A style that is not
        `proven` there takes less where its share of the account gives less: that, or the
        smallest trade the broker allows. Everything else is sized by the style's share, and
        where the smallest trade risks more than that share, the owner is asked. Where the open
        trades leave room for less than half of it, there is no trade."""
        cur, least = account.currency, per_lot * info.volume_min
        budget = account.equity * self._share(style)
        most = account.equity * self.s.get("max_trade_risk")
        limit = min(most, room)
        bound = "the limit for all open trades leaves" if room < most else "one trade may lose at most"
        if not limit > 0:
            return 0.0, "skip", ROOM if account.equity > 0 else EMPTY
        too_big = f"the smallest trade the broker allows would risk {least:,.2f} {cur}, and {bound} {limit:,.2f}"
        lots = self._gold_lots(info.name, strong)
        if lots:
            wanted = self._asks(style, info, per_lot, account, strong, proven)
            alone = min(wanted, fit(info, most / per_lot))  # what it would be with no other trade open
            volume = min(alone, fit(info, limit / per_lot))
            if volume < alone * 0.5:
                return 0.0, "skip", ROOM
            if volume < info.volume_min or volume <= 0:
                return 0.0, "skip", too_big
            if wanted > lots + 1e-9:  # more than the owner chose: theirs to say
                return volume, "ask", (f"the smallest trade the broker allows is {wanted:g} lots, more than the "
                                       f"{lots:g} you set")
            cut = (f"{wanted:g} lots would risk {per_lot * wanted:,.2f} {cur}, and {bound} {limit:,.2f}, "
                   f"so it is {volume:g}") if volume < wanted else ""
            return volume, "take", cut
        if room < min(budget, most) * 0.5:
            return 0.0, "skip", ROOM
        volume = fit(info, min(budget, limit) / per_lot)
        if volume >= info.volume_min and volume > 0:
            return volume, "take", ""
        if least > limit:
            return 0.0, "skip", too_big
        return info.volume_min, "ask", (f"the smallest trade the broker allows risks {least:,.2f} {cur}, "
                                        f"more than the {budget:,.2f} this style may")

    def _gold_stops(self, gold: Symbol):
        """For each style: how far its stop-loss on gold would be right now, and what a lot
        would lose there, or None where that cannot be said. Raises Mt5Error."""
        _bid, ask = self.terminal.tick(gold.name)
        for style in STYLES.values():
            bars = self.terminal.bars(gold.name, style.timeframe, SIZING_BARS)
            stop = atr(bars, 14)[-1] * style.stop_atr if len(bars) >= 20 else 0.0
            yield style, stop, self.terminal.loss_per_lot(gold.name, 1, ask, ask - stop) if stop > 0 else None

    def _gold_sizes(self, supposed: dict[str, float] | None = None) -> dict[tuple[str, bool], float] | None:
        """Each style's gold trade right now if no other trade were open, for a usual and for
        a strong case, in lots: with the settings as they are, or as supposed. None when that
        cannot be worked out. Each style counts as one that made money: one that did not
        trades the smaller of this and what its share gives, so that no comparison with a size
        by risk comes out differently for it."""
        gold, a = self.names.get(self.m.gold), self.account
        if not gold or not a:
            return None
        sizes = {}
        try:
            with self.s.suppose(supposed or {}):
                for style, _stop, per_lot in self._gold_stops(gold):
                    if not per_lot:
                        return None
                    for strong in (False, True):
                        sizes[style.name, strong] = self._size(style, gold, per_lot, a, math.inf, strong)[0]
        except Mt5Error:
            return None
        return sizes

    def sizes(self) -> str:
        """What a gold trade would be right now, for each style."""
        gold, a = self.names.get(self.m.gold), self.account
        if not gold or not a:
            return "Gold is not known yet. Try again in a minute."
        try:
            room = a.equity * self.s.get("max_open_risk") - self._open_risk(
                [p for p in self.terminal.positions() if self._style(p)])
            lines = [f"What a trade on {gold.name} would be right now, with {a.equity:,.2f} {a.currency} in the account:"]
            unproven: list[str] = []
            for style, stop, per_lot in self._gold_stops(gold):
                if not per_lot:
                    lines.append(f"{style.name.upper()}: not known just now")
                    continue
                proven = self._proven(style, gold.name)
                volume, what, why = self._size(style, gold, per_lot, a, room, proven=proven)
                said = {"ask": f"it would ask you first: {why}", "skip": f"no trade: {why}"}.get(what) or (
                    f"{volume:g} lots, which lose {per_lot * volume:,.2f} {a.currency} "
                    f"({per_lot * volume / a.equity:.1%}) at the stop-loss" + (f" ({why})" if why else ""))
                if what == "take" and not proven and self._asks(style, gold, per_lot, a, proven=False) < self._asks(
                        style, gold, per_lot, a):
                    unproven.append(style.name.upper())
                lines.append(f"{style.name.upper()}: stop-loss about {stop:,.2f} away. " + said)
            lots, strong = self._gold_lots(gold.name), self._gold_lots(gold.name, True)
            if strong and strong != lots:
                lines.append(f"A strong case asks for {strong:g} lots, cut in the same way, and is taken as a "
                             "usual one where the room is too small for that.")
            if unproven:
                lines.append(f"Smaller than your {lots:g} lots: {', '.join(unproven)}. Your size counts in full for "
                             "a style once the backtest shows that it made money on gold (/lessons). Until then it "
                             "trades what its share of the account gives, or the broker's smallest size.")
        except Mt5Error as e:
            return f"MetaTrader 5 did not answer: {str(e)[:200]}"
        return "\n".join(lines)

    def even(self, names: list[str]) -> str:
        """Move the stop-loss of a trade to the price it was opened at."""
        ours = [p for p in self.terminal.positions() if self._style(p)]
        if not ours:
            return "The bot has no open trade."
        pos = next((p for p in ours if names and names[0] == str(p.ticket)), None)
        if pos is None:
            rows = [[(f"{self._style(p).name} {p.symbol} {self._money(p.profit)}", f"be {p.ticket}")] for p in ours]
            return Message("Whose stop-loss should go to its entry price?", rows)
        info, tag = self._symbol(pos.symbol), f"{self._style(pos).name} {pos.symbol}"
        if pos.sl and (pos.sl - pos.price) * pos.side >= 0:
            return f"{tag}: its stop-loss ({exact(pos.sl, info)}) is at its entry price or better already."
        bid, ask = self.terminal.tick(pos.symbol)
        level = round(pos.price, info.digits) if info else pos.price
        room = (bid - level) if pos.side > 0 else (level - ask)
        if room <= 0 or (info and room < (info.stops_level + 1) * info.point):
            return (f"{tag}: not yet. The price ({exact(bid if pos.side > 0 else ask, info)}) has to be "
                    f"{'above' if pos.side > 0 else 'below'} the entry price {exact(level, info)} first, by more than the "
                    "broker's smallest distance for a stop.")
        if pos.sl and "first" not in self._note(pos.ticket):  # a trailing stop goes by the first distance
            self._note(pos.ticket, first=(pos.price - pos.sl) * pos.side)
        answer = self.terminal.move_stop(pos, level)
        if answer is None or answer.code not in DONE:
            return f"{tag}: the broker did not move the stop-loss ({answer.comment if answer else 'no answer'})."
        self._note(pos.ticket, moved="even")
        was = f"from {exact(pos.sl, info)} " if pos.sl else ""
        return (f"{tag}: stop-loss moved {was}to the entry price {exact(level, info)}. "
                "From here this trade can lose no more than its costs.")

    # Reports -------------------------------------------------------------

    def _closed(self, days: int = 3650) -> list:
        return [c for c in self.terminal.history(days) if self._style(c)]

    def _money(self, amount: float) -> str:
        return f"{amount:+,.2f} {self.account.currency if self.account else ''}".strip()

    def profit(self) -> str:
        closed = self._closed()
        if not closed:
            return "No trade has been closed yet."
        lines = []
        for style in STYLES.values():
            own = [c.profit for c in closed if self._style(c) is style]
            if own:
                won = [p for p in own if p > 0]
                lost = [p for p in own if p <= 0]
                lines.append(
                    f"{style.name.upper()}: {self._money(sum(own))}, {len(won)} of {len(own)} won"
                    + (f", average win {sum(won) / len(won):,.2f}" if won else "")
                    + (f", average loss {-sum(lost) / len(lost):,.2f}" if lost else "")
                )
        symbols = {}
        for c in closed:
            symbols[c.symbol] = symbols.get(c.symbol, 0.0) + c.profit
        lines.append("By symbol: " + ", ".join(f"{n} {p:+,.2f}" for n, p in sorted(symbols.items(), key=lambda x: -x[1])))
        open_now = [p for p in self.terminal.positions() if self._style(p)]
        for trades, said in ((closed, "Total: {} from {}"), (open_now, "Open now: {} in {}")):
            if trades:
                lines.append(said.format(self._money(sum(t.profit for t in trades)),
                                         f"{len(trades)} trade{'' if len(trades) == 1 else 's'}"))
        return "\n".join(lines)

    def daily(self) -> str:
        days: dict[str, list[float]] = {}
        for c in self._closed(60):
            days.setdefault(self._when(c.time)[:10], []).append(c.profit)
        lines = [
            f"{day}: {self._money(sum(own))}, {sum(p > 0 for p in own)} of {len(own)} won"
            for day, own in sorted(days.items())[-10:]
        ]
        return "\n".join(["The last days with closed trades (broker's time):", *lines]) if lines else (
            "No trade has been closed in the last 60 days."
        )

    def trades(self) -> str:
        lines = [
            f"{self._when(c.time)} {self._style(c).name} {c.symbol} {'long' if c.side > 0 else 'short'} "
            f"{self._money(c.profit)}" for c in self._closed()[-10:]
        ]
        return "\n".join(["The last trades (broker's time):", *lines]) if lines else "No trade has been closed yet."

    @staticmethod
    def _when(stamp: int) -> str:
        """The broker's clock comes as if it were UTC."""
        return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M")

    def lessons(self) -> str:
        server = self.account.server if self.account else ""
        known = self.study.known.get(server) if self.study else None
        if not known:
            running = self.study and self.study.running
            return "No backtest on this broker's prices yet." + (" One is running now." if running else "")
        lines = [f"Backtest on {server}, {self._when(int(known.at))[:10]} (1R is what a trade risks):"]
        words = {"works": "Made money", "unclear": "No clear profit", "unknown": "Too few trades to say",
                 "weak": "Lost a little, so the judge asks you at best", "loses": "Lost money, so the judge holds it back"}
        for grade, title in words.items():
            own = sorted(((k, v) for k, v in known.lessons.items() if v.grade == grade), key=lambda x: -x[1].all.total)
            if own:
                lines.append(f"{title}:")
                lines += [
                    f"  {key.replace(':', ' on ', 1)}: {v.all.total:+.0f}R in {v.all.trades} trades"
                    + (", trailing stop helps" if v.trail_helps and grade != "loses" else "")
                    + (f" ({v.trail.total:+.0f}R with a trailing stop)" if grade != "loses" and v.trail.trades else "")
                    + (" (from an earlier test)" if key in known.missing else "") for key, v in own
                ]
        if known.missing:
            reasons: dict[str, list[str]] = {}
            for key, why in known.missing.items():
                reasons.setdefault(why, []).append(key.replace(":", " on ", 1))
            lines.append("Could not be tested this time, the bot tries again tomorrow:")
            lines += [f"  {', '.join(keys)}: {why}" for why, keys in reasons.items()]
        lines.append("Coins count together, and only while they were among the biggest movers. Spread and financing "
                     "are counted, commission is not. Past prices are no promise.")
        return "\n".join(lines)

    def close(self, names: list[str]) -> str:
        """Styles and places both narrow it down: "nitro gold" is nitro's trade on gold."""
        ours = [p for p in self.terminal.positions() if self._style(p)]
        if not ours:
            return "The bot has no open trade."
        rows = [[(f"{self._style(p).name} {p.symbol} {self._money(p.profit)}", f"close {p.ticket}")] for p in ours]
        if not names:
            return Message("Which one? Pressing it closes it at once.", rows)
        gold = self.names.get(self.m.gold)

        def places(p: Position) -> set[str]:
            group = "gold" if gold and gold.name == p.symbol else "crypto"
            wants = {want.lower() for want, s in self.names.items() if s.name == p.symbol}
            return {str(p.ticket), p.symbol.lower(), group} | wants

        # "all" narrows nothing down and widens nothing either: "all gold" is every trade on gold.
        by, where = {n for n in names if n in STYLES}, {n for n in names if n not in STYLES and n != "all"}
        wanted = [p for p in ours if (not by or self._style(p).name in by) and (not where or places(p) & where)]
        if where - set().union(*map(places, ours)):
            wanted = []  # a word that names none of them: a sentence, or a slip, is no reason to close a trade
        if not wanted:
            return Message(f"No open trade fits \"{' '.join(names)}\". These are open, and pressing one closes it:", rows)
        lines = []
        for p in wanted:
            try:
                why = self._close(p, self._symbol(p.symbol), "closed by you", again=False)
            except Mt5Error as e:  # the others are still closed
                why = str(e)
            lines.append(f"{self._style(p).name} {p.symbol}: " + (f"NOT closed, {why}" if why else "closed"))
        return "\n".join(lines)

    def switches(self) -> str:
        def state(name: str) -> str:
            return f"{name} {'OFF' if self.off(name) else 'on'}"

        gold = self.names.get(self.m.gold)
        assets = [state("gold") + (f" ({gold.name})" if gold else " (not offered)"), state("crypto")]
        singles = [s.name for s in self.names.values() if self.off(s.name)]
        lines = [
            "Styles: " + ", ".join(state(name) for name in STYLES),
            "Asking you about setups that nearly fit: " + ("OFF" if self.off("ask") else "on"),
            "Arguing about each trade: " + ("OFF" if self.off("judge") else "on")
            + (", tighter trailing stops " if self.s.on("trail_tight") else ", trailing stops ")
            + ("on every trade but swing's" if self.s.on("trail_always") else "where the backtest favours them")
            + ": " + ("OFF" if self.off("trail") else "on"),
            "No new trades around big news for the dollar: " + (
                "not in use" if not (self.news and self.m.news_minutes) else "OFF" if self.off("news") else "on"),
            "Assets: " + ", ".join(assets),
            "Crypto movers now: " + (", ".join(self.movers) or "none"),
        ]
        if singles:
            lines.append("Switched off one by one: " + ", ".join(singles))
        return "\n".join(lines)

    def status(self, switches: bool = True) -> str:
        lines = []
        if self.account:
            a = self.account
            kind = "REAL" if a.real else "demo"
            lines.append(f"{kind} account {a.login} on {a.server}: equity {a.equity:,.2f} {a.currency}"
                         + (f", of which {a.credit:,.2f} is the broker's credit" if a.credit > 0 else ""))
            day = self.store.number("day_start")
            if day:
                lines.append(f"Today: {self._money(a.equity - day)}")
        try:
            everything = self.terminal.positions()
            ours = [p for p in everything if self._style(p)]
        except Mt5Error as e:
            everything = ours = []
            lines.append(f"Open trades unknown: {e}")
        lines += self._looking(everything, ours)
        waiting = [str(n) for n, q in self.questions.items() if q[0] > time.monotonic()]
        if waiting:
            lines.append("Waiting for your /yes or /no on question " + ", ".join(waiting))
        if self.store.get("halted"):
            lines.append(f"New trades are off: {self.store.get('halted')}")
        elif self.store.get("loss_day") == self._today():
            lines.append("New trades are off: daily loss limit, until 00:00 UTC")
        changed = self.s.changed()
        if changed and switches:
            lines.append("Changed settings: " + ", ".join(
                f"{SETTINGS[n].title.lower()} {self.s.show(n)}" for n in changed))
        return "\n".join([*lines, *([self.switches()] if switches else [])])

    def _looking(self, everything: list[Position], ours: list[Position]) -> list[str]:
        """A line for each style: what it holds, where it looks for a trade, and where not."""
        lines = []
        for style in STYLES.values():
            universe = self._universe(style)
            held = [p for p in ours if self._style(p) is style]
            parts = [
                f"holds {p.symbol} {'long' if p.side > 0 else 'short'} {p.volume:g} from "
                f"{exact(p.price, self._symbol(p.symbol))}, stop {exact(p.sl, self._symbol(p.symbol))}"
                + (f", now {self._money(p.profit)}" if p.profit else "") for p in held
            ]
            free = [n for n in universe if n not in {p.symbol for p in held}]
            a = self.account
            taken = set() if a is None or a.hedging else {p.symbol for p in everything}
            stopped = "" if not a or (a.trade_allowed and a.connected) else (
                "MetaTrader has no connection to the broker" if not a.connected else
                LOCKED if a.locked else 'the "Algo Trading" button in MetaTrader is off')
            whys = {}
            for n in free:
                why = stopped or ("another trade is open there" if n in taken else self._allowed(style, n))
                if not why and (lesson := self._lesson(style, n)) and lesson.grade == "loses" and not self.off("judge"):
                    why = "held back by the judge: it lost money in the backtest"
                whys.setdefault(why, []).append(n)
            looking = whys.pop("", [])
            if looking:
                parts.append("looking for a trade on " + ", ".join(looking))
            if stopped or self.off(style.name) or (len(whys) == 1 and not looking and next(iter(whys)) != "switched off"):
                parts.append("not looking: " + (stopped or next(iter(whys), "switched off")))
            else:
                parts += [f"not on {', '.join(ns)} ({why})" for why, ns in whys.items()]
            lines.append(f"{style.name.upper()} ({style.timeframe} candles): " + "; ".join(parts or ["nothing to trade"]))
        return lines

    # Why, outlook and news -----------------------------------------------

    def _count(self, style: Style, kind: str, what: str = "", symbol: str = "", asked: str | None = None) -> None:
        """Kept for /why. "candles": a finished candle was read. "idle": no setup was looked for
        on it, and why. "setups": it held a setup. "ends": what became of that, which is also
        counted for the day's report. `asked`: the day of the question that this is the answer to."""
        self.tally.setdefault("since", time.time())
        own = self.tally.setdefault(style.name, {})
        if what:
            group = own.setdefault(kind, {})
            group[what] = group.get(what, 0) + 1
            if kind == "ends":
                own["last"] = [time.time(), symbol, what]
                # The day's report counts each setup once, on the day it was seen: an answer takes
                # the place of its question there, and one that comes on a later day is no setup of that day.
                if self.ends is not None and asked in (None, self.store.get("day")):
                    if asked and self.ends.get(ASKED, 0) > 1:
                        self.ends[ASKED] -= 1
                    elif asked:
                        self.ends.pop(ASKED, None)
                    self.ends[what] = self.ends.get(what, 0) + 1
        else:
            own[kind] = own.get(kind, 0) + 1
        self.tallied = True

    def why(self) -> Message:
        """What became of each signal, what holds the bot back, and what to do about it."""
        since, lines, met = self.tally.get("since"), [], []
        if since:
            lines.append(f"What became of each signal since {self._when(int(since))} UTC:")
        else:
            lines.append("No candle has finished since the count began. Each style acts when one of its candles "
                         "finishes: every 15 minutes, hour, 4 hours or day.")
        lines += [""] if since else []
        for style in STYLES.values() if since else ():
            own = self.tally.get(style.name, {})
            ends, idle, setups = own.get("ends", {}), own.get("idle", {}), own.get("setups", 0)

            def listed(group: dict) -> str:
                return ", ".join(f"{how} ({n})" for how, n in sorted(group.items(), key=lambda x: -x[1]))

            text = f"{style.name.upper()}: {own.get('candles', 0)} finished candles"
            if idle:
                text += f", {sum(idle.values())} of them not looked at: {listed(idle)}"
            text += f". {setups} setup{'' if setups == 1 else 's'}: {listed(ends)}" if setups else ". No setup"
            if own.get("last"):
                at, symbol, how = own["last"]
                text += f". The last: {self._when(int(at))} UTC on {symbol}, {how}"
            lines.append(text)
            met += [*ends, *idle]
        met += [SHORT] if any(self._allowed(STYLES[name], symbol) == SHORT for name, symbol in self.short) else []
        hints = list(dict.fromkeys(HINTS[how] for how in met if how in HINTS))
        if hints:
            lines += ["", "What can be done about it:", *hints]
        try:
            everything = self.terminal.positions()
            lines += ["", "Right now:", *self._looking(everything, [p for p in everything if self._style(p)])]
        except Mt5Error as e:
            lines += ["", f"Right now MetaTrader 5 does not answer: {str(e)[:200]}"]
        if self.arguments:
            lines += ["", "The last arguments about a trade:", "\n\n".join(self.arguments[-3:])]
        text = "\n".join(lines)
        return Message(text, [[("Count afresh", "~why new"), ("Sizes", "~sizes"), ("Lessons", "~lessons")], *BACK])

    def outlook(self) -> Message:
        """The big picture of each symbol, as the long view reads its daily candles."""
        gold = self.names.get(self.m.gold)
        lines = ["The big picture, from daily candles:"]
        try:
            held = {p.symbol: p for p in self.terminal.positions() if self._style(p) is SWING}
        except Mt5Error:
            held = {}
        for symbol in dict.fromkeys([*([gold.name] if gold else []), *self._own(SWING), *self.movers]):
            try:
                self.terminal.watch(symbol)
                bars = self.terminal.bars(symbol, SWING.timeframe, SWING.bars)
            except Mt5Error:
                bars = []
            if len(bars) < SETTLED + 50:
                lines.append(f"{symbol}: too few daily candles to say ({len(bars)})")
                continue
            views = long_views(bars)
            # The first candles say nothing yet: the averages need a run of them.
            days = next((n for n in range(1, len(views) - SETTLED) if views[-1 - n] != views[-1]), 0)
            close, word = bars[-1][4], {1: "UP", -1: "DOWN", 0: "no clear direction"}[views[-1]]
            lasted = f"{days} day{'' if days == 1 else 's'}" if days else f"at least {len(views) - SETTLED} days"
            text = (f"{symbol}: {word} for {lasted}. Price {exact(close, self._symbol(symbol))}, "
                    f"5 days {close / bars[-6][4] - 1:+.1%}, 21 days {close / bars[-22][4] - 1:+.1%}.")
            past = [f"{name} on {percent(right, of)} of {of} days"
                    for name, (right, of) in zip(("UP", "DOWN"), view_record(bars).values()) if of]
            if past:
                text += f" Its past calls were right: {', '.join(past)}."
            if symbol in self._own(SWING):
                pos, lesson = held.get(symbol), self._lesson(SWING, symbol)
                if pos:
                    text += f" SWING holds it {'long' if pos.side > 0 else 'short'}, now {self._money(pos.profit)}."
                elif self._allowed(SWING, symbol):
                    text += f" SWING does not trade it: {self._allowed(SWING, symbol)}."
                else:
                    text += " SWING waits for its next signal there."
                if lesson:
                    text += (f" In the backtest it made {lesson.all.total:+.0f}R in {lesson.all.trades} trades there, "
                             f"{lesson.all.wins} of them won.")
            lines.append(text)
        lines.append(
            "UP: the 20-day average is above the 50-day and the price above the 200-day. DOWN: the reverse. That is "
            "where the price has been heading, not a forecast. A call was right when the price was further that way "
            f"{AHEAD} daily candles later. A market that mostly rose, or mostly fell, makes one of the two look right "
            "whatever the averages said. SWING opens a trade when the 20-day average crosses the 50-day on that side "
            "of the 200-day, and holds it until they cross back: weeks, sometimes months."
        )
        return Message("\n".join(lines), [[("News", "~news"), ("Lessons", "~lessons")], *BACK])

    def _news_near(self):
        """Big news for the dollar that is close enough to stop new trades, or None."""
        if not self.news or self.off("news"):
            return None
        return self.news.near(self.m.news_minutes)

    def headlines(self) -> Message:
        """News that is due for the dollar, and what the papers write."""
        if not self.news:
            return Message("News is not available here.", BACK)
        minutes, guarded = self.m.news_minutes, self.m.news_minutes and not self.off("news")
        self.news.refresh()
        coming = self.news.coming()
        if not self.news.known:
            lines = ["This week's calendar of economic news could not be fetched." + (
                " Until it can, the bot trades without it." if guarded else "")]
        else:
            # The calendar holds one week: towards its end, three days ahead is more than it knows.
            span = "in the next three days" if self.news.covers(72) else "in what is left of this week"
            lines = [f"News for the dollar {span} (UTC):"] if coming else [
                f"No news that moves the dollar much is due {span}."]
            lines += [f"  {e.when()} {'BIG: ' if e.impact == 'High' else ''}{e.title}" for e in coming]
            if not self.news.covers(72):
                lines.append("The calendar ends with this week. Next week's is read as soon as it is out.")
        if guarded:
            span = f"{minutes} minute{'' if minutes == 1 else 's'}"
            lines.append(f"The bot opens no trade from {span} before to {span} after news marked BIG. "
                         "Open trades keep their stop-loss. To trade through it: /off news")
        else:
            lines.append("The bot does not stop for news: that is switched off.")
        for query, title in (("gold price", "Gold"), ("bitcoin", "Bitcoin")):
            heads = self.news.headlines(query)
            if heads:
                lines += ["", f"{title} in the headlines:", *(f"  {head}" for head in heads)]
        lines += ["", "The headlines are for you to read. The bot does not trade on them."]
        return Message("\n".join(lines), [[("Outlook", "~outlook"), ("Again", "~news")], *BACK])

    # Risk limits ---------------------------------------------------------

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).date().isoformat()

    def _limits(self, account: Account) -> None:
        """Daily loss and drawdown, counted on the whole account's equity."""
        equity, today = account.equity, self._today()
        if self.store.get("day") != today:
            if self.store.get("day"):
                self._day_report(account)
            self.ends = {}
            self.store.set(day=today, day_start=repr(equity), closes="{}", ends="{}")
        if self.store.number("day_start") <= 0 < equity:  # money has come in: the day counts from here
            self.store.set(day_start=repr(equity))
        began = self.store.number("day_start")  # an account without money has nothing to lose, and no share of it
        if self.store.get("loss_day") != today and began > 0 and equity <= began * (1 - self.s.get("daily_loss_limit")):
            self.store.set(loss_day=today)
            self.telegram.send(
                f"Daily loss limit reached (equity {equity:,.2f} {account.currency}). "
                "No new trades until 00:00 UTC. Open trades keep their stop-loss."
            )
        halted = self.store.get("halted")
        if self.store.number("peak") < equity:
            self.store.set(peak=repr(equity))
        peak = self.store.number("peak")
        if halted != DRAWDOWN and peak > 0 and equity <= peak * (1 - self.s.get("max_drawdown")):
            # A pause that this replaces is still the owner's, also for the version before, which kept it here.
            self.store.set(halted=DRAWDOWN, paused="1" if halted == PAUSED else self.store.get("paused"))
            self.telegram.send(
                f"HALTED: equity {equity:,.2f} is {(1 - equity / peak) * 100:.1f}% below its peak. "
                "No new trades. Open trades keep their stop-loss.\nTo continue, send /resume"
            )

    def _day_report(self, account: Account) -> None:
        """Sent once a day. If it does not come, the bot or the PC is not running."""
        closes = json.loads(self.store.get("closes") or "{}")
        n = closes.get("n", 0)
        done = (f"{n} trade{'' if n == 1 else 's'} closed, {closes['wins']} won, {self._money(closes['sum'])}"
                if n else "no trades closed")
        seen = ""
        if self.ends is not None:  # None: a version that did not count them yet ran for a part of that day
            seen = "\nSetups that day: " + ", ".join(
                f"{how} ({n})" for how, n in sorted(self.ends.items(), key=lambda x: (-x[1], x[0]))
            ) + "." if self.ends else "\nNo style saw a setup that day."
        self.telegram.send(Message(
            f"Daily report for {self.store.get('day')}: {done}.\nEquity {account.equity:,.2f} {account.currency} "
            f"({self._money(account.equity - self.store.number('day_start'))} since that day began).{seen}",
            [[("Why no trade?", "why"), ("Profit", "profit"), ("Menu", "menu")]],
        ))

    def _open_risk(self, positions: list[Position]) -> float:
        """What the bot's open trades lose together if every stop-loss is hit."""
        total = 0.0
        for p in positions:
            loss = self.terminal.loss_per_lot(p.symbol, p.side, p.price, p.sl) if p.sl else None
            if loss is None:
                return math.inf  # a trade without a known stop: nothing new until that is solved
            if (p.sl - p.price) * p.side < 0:  # a stop beyond the entry is a locked-in profit
                total += loss * p.volume
        return total

    # Trading -------------------------------------------------------------

    def _style(self, pos: Position) -> Style | None:
        names = list(STYLES)
        index = pos.magic - MAGIC - 1
        return STYLES[names[index]] if 0 <= index < len(names) else None

    def _report_closed(self, positions: list[Position]) -> None:
        known, notes = json.loads(self.store.get("tickets", "{}")), json.loads(self.store.get("notes") or "{}")
        now = {str(p.ticket): f"{self._style(p).name} {p.symbol} {'long' if p.side > 0 else 'short'}"
               for p in positions}
        told: set[str] = set()
        for ticket, what in known.items():
            if ticket in now:
                continue
            ended = self.terminal.outcome(int(ticket))
            if ended is None:  # MetaTrader has not booked it yet: look again next round
                now[ticket] = what
                continue
            profit, why = ended
            note = notes.pop(ticket, {})
            if why == "closed":  # the broker does not say why the bot did it
                why = note.get("why", why)
            elif why == "stop-loss" and note.get("moved"):
                why = "stop-loss at its entry price" if note["moved"] == "even" else "trailing stop"
            currency = self.account.currency if self.account else ""
            self.live = None  # counted anew before the next argument
            closes = json.loads(self.store.get("closes") or "{}")
            closes = {"n": closes.get("n", 0) + 1, "wins": closes.get("wins", 0) + (profit > 0),
                      "sum": closes.get("sum", 0.0) + profit}
            # Saved together with the ticket's removal, so that a trade is never counted twice.
            self.store.set(closes=json.dumps(closes), notes=json.dumps(notes), tickets=json.dumps(
                {k: v for k, v in known.items() if k != ticket and k not in told} | now
            ))
            told.add(ticket)
            self.telegram.send(Message(
                f"CLOSED {what}: {profit:+,.2f} {currency} ({why})\n"
                f"Today so far: {closes['sum']:+,.2f} {currency} from {closes['n']} closed trade"
                + ("" if closes["n"] == 1 else "s"), [[("Status", "status"), ("Profit", "profit")]],
            ))
            self._rest(what, profit, note.get("risk"))
        if now != known:
            self.store.set(tickets=json.dumps(now))

    def _rest(self, what: str, profit: float, risk: float | None = None) -> None:
        """After several losses in a row on one symbol, a style leaves it alone for a while.
        `risk` is what the trade could lose at its first stop-loss, where that is known: one
        that ended at about nothing, as most do behind a stop at the entry price, is neither
        a loss nor a win here."""
        name, symbol = what.rsplit(" ", 1)[0].split(" ", 1)
        key = f"losses:{name}:{symbol}"
        if risk and abs(profit) < SLIGHT * risk:
            return
        losses = int(self.store.number(key)) + 1 if profit < 0 else 0
        if self.m.cooldown_losses and losses >= self.m.cooldown_losses:
            until = time.time() + self.m.cooldown_hours * 3600
            self.store.set(**{f"cool:{name}:{symbol}": repr(until)})
            self.telegram.send(
                f"{name.upper()} lost {losses} times in a row on {symbol} and rests there for "
                f"{self.m.cooldown_hours} hours. To end the rest: /on {name}"
            )
            losses = 0
        self.store.set(**{key: str(losses)})

    def _note(self, ticket: int, **news) -> dict:
        """What the bot keeps about an open trade: what it risked, how far the candle it began
        in had gone by then, how far its first stop was, whether the backtest's rule moves the
        stop, by which rule the stop follows now and from which candle on, whether it has moved,
        and why the bot closed the trade."""
        notes = json.loads(self.store.get("notes") or "{}")
        note = notes.setdefault(str(ticket), {})
        if news:
            note.update(news)
            self.store.set(notes=json.dumps(notes))
        return note

    def _trails(self, style: Style, symbol: str) -> tuple[bool, bool]:
        """Whether the backtest says that a stop-loss which follows the price pays for this
        style here, and whether the owner wants one on every trade."""
        lesson = self._lesson(style, symbol)
        # The long view is meant to sit through pullbacks: there only the backtest decides.
        return bool(lesson and lesson.trail_helps), self.s.on("trail_always") and style is not SWING

    def _lock(self) -> Lock:
        """How a stop-loss follows, as the owner has set it."""
        return TIGHT if self.s.on("trail_tight") else FAST

    def _rule(self, followed: bool) -> str:
        """The name of the rule by which a trade's stop-loss follows as things stand, or none."""
        return "" if self.off("trail") or not followed else "tight" if self._lock() is TIGHT else "fast"

    def _follow(self, style: Style, pos: Position, info: Symbol | None, since: list) -> None:
        """Move the stop-loss behind a trade that is ahead. Where the backtest says that this
        pays, it is done each time a candle finishes: that is settled while the trade is new,
        because the backtest only knows trades that were followed from their start. Where the
        owner wants it on every trade, it is done for each open one at every look at the
        price. A trade that comes under a rule later than at its start is followed by what
        the price does from then on. `since` holds the candles finished since the trade began."""
        note = self._note(pos.ticket)
        helps, always = self._trails(style, pos.symbol)
        new = "trail" not in note or "first" not in note
        if new:
            # The first distance may be on record already: the owner can move a stop before this.
            stop = note.get("first") or ((pos.price - pos.sl) * pos.side if pos.sl else 0)
            note = self._note(pos.ticket, first=stop, trail=bool(len(since) <= 1 and stop > 0 and helps))
        if info is None or not note["first"] > 0:
            return
        rule = self._rule(note["trail"] or always)
        if rule != note.get("rule", "") or (rule and "from" not in note):
            # Followed from now on, or by another rule than until now: what the price did before
            # closes the trade for nobody. The candles count that begin after this moment, and all
            # of them only for a trade that the backtest's rule follows from its start.
            start = 0 if new and note["trail"] else since[-1][0] if since else pos.time - SECONDS[style.timeframe]
            note = self._note(pos.ticket, rule=rule, **({"from": start} if rule else {}))
        if not rule:
            return
        now, entry = stop_of(pos), round(pos.price, info.digits)
        # Not the candle that was running at that moment, which is the first to finish after it.
        later = [bar for bar in since if bar[0] > note["from"]][1:] if note["from"] else since
        followed = [bar for bar in later if bar is not since[0] or counts(note, bar, pos.side)]
        reached = [max(b[2] for b in followed) if pos.side > 0 else min(b[3] for b in followed)] if followed else []
        if always:
            bid, ask = self.terminal.tick(pos.symbol)
            reached.append(bid if pos.side > 0 else ask)
        if not reached:
            return
        best = max(reached) if pos.side > 0 else min(reached)
        sl = round(trailed(pos.side, pos.price, note["first"], best, now, self._lock()), info.digits)
        # A stop at the entry price or better already: followed at every look, it moves on in steps,
        # so that neither the broker nor the owner hears of every tick.
        step = STEP * note["first"] if always and (now - entry) * pos.side >= 0 else 0.0
        # Both prices lie on the symbol's grid, the new one by rounding: half a point is no difference.
        if (sl - now) * pos.side > max(info.point, step) - 0.51 * info.point:
            self._move(style, pos, info, sl)

    def _move(self, style: Style, pos: Position, info: Symbol, sl: float) -> None:
        """Put a trade's stop-loss at a better price, or close the trade if the price is
        beyond that already."""
        bid, ask = self.terminal.tick(pos.symbol)
        room = (bid - sl) if pos.side > 0 else (sl - ask)
        if room <= 0:
            self._close(pos, info, "trailing stop")
            return
        if room < (info.stops_level + 1) * info.point:
            return  # nearer than the broker allows: tried again next round
        answer = self.terminal.move_stop(pos, sl)
        if answer is not None and answer.code in DONE:
            entry = round(pos.price, info.digits)
            self._note(pos.ticket, moved="even" if sl == entry else True)
            safe = (sl - entry) * pos.side >= 0 > (stop_of(pos) - entry) * pos.side
            kept = self.terminal.loss_per_lot(pos.symbol, pos.side, pos.price, sl) if sl != entry else None
            self.telegram.send(
                f"{style.name.upper()} moved the stop-loss of {pos.symbol} "
                + (f"from {exact(pos.sl, info)} " if pos.sl else "")
                + f"to {exact(sl, info)}"
                + (f", which keeps {self._money(kept * pos.volume)} of its profit" if kept else "")
                + (". That is its entry price or better: this trade can lose no more than its costs." if safe else "")
            )
        else:
            log.warning("Could not move the stop of %s: %s", pos.symbol, answer.comment if answer else "no answer")

    def _following(self, style: Style, info: Symbol, side: int, price: float, sl: float) -> str:
        """What a new trade's message says about its stop-loss, where that follows the price.
        `sl` is the stop-loss as it is sent: the distance to it is the one that counts."""
        helps, always = self._trails(style, info.name)
        if self.off("trail") or not (helps or always):
            return ""
        lock, lesson = self._lock(), self._lesson(style, info.name)

        def at(share: float) -> str:
            """The first price the symbol can have at which the trade is that far ahead."""
            points = (price + share * (price - sl)) * 10 ** info.digits
            first = math.ceil(points - 1e-6) if side > 0 else math.floor(points + 1e-6)
            return exact(first / 10 ** info.digits, info)

        # About: the trade may be filled at another price than the one asked for.
        keeps = f"keeps {lock.keep:.0%} of the best profit so far"
        text = (f"\nThe stop-loss follows by itself: from about {at(lock.since)} on it {keeps}"
                if lock.since <= lock.even else
                f"\nThe stop-loss follows by itself: once the price reaches about {at(lock.even)} it moves to the "
                f"entry price, and from about {at(lock.since)} on it {keeps}")
        text += "." if always else ", each time a candle finishes."
        # Its numbers are those of the usual rule. Where a stop that follows did better, nothing is to be said.
        if lock is FAST and lesson and lesson.trail.total < lesson.all.total:
            text += (f" In the backtest here a stop that stays did better: {lesson.all.total:+.1f}R against "
                     f"{lesson.trail.total:+.1f}R. /settings")
        return text

    def _place(self, style: Style, symbol: str) -> str:
        """What the lessons about this style call the symbol."""
        gold = self.names.get(self.m.gold)
        return symbol if style.only or (gold and gold.name == symbol) else MOVERS

    def _lesson(self, style: Style, symbol: str):
        server = self.account.server if self.account else ""
        return self.study.about(server, style.name, self._place(style, symbol)) if self.study else None

    def _argue(self, style: Style, symbol: str, side: int):
        """The bull and the bear on this trade."""
        if self.live is None:
            live: dict[str, tuple[int, int, float]] = {}
            try:
                for c in self._closed():
                    n, wins, total = live.get(self._style(c).name, (0, 0, 0.0))
                    live[self._style(c).name] = (n + 1, wins + (c.profit > 0), total + c.profit)
                self.live = live
            except Mt5Error as e:  # argued without it: a signal must not be lost over this
                log.warning("%s", e)
        lesson, trend = self._lesson(style, symbol), 0
        for look in range(5 if lesson else 0):  # MetaTrader may have to load candles it was not asked for lately
            if look:
                time.sleep(MOMENT)
            try:
                higher = self.terminal.bars(symbol, HIGHER[style.timeframe], HIGHER_BARS)
                trend = longer_trend([bar[4] for bar in higher])
            except Mt5Error as e:
                log.warning("%s", e)
            if trend:
                break
        d = debate(lesson, self._place(style, symbol), side, trend, (self.live or {}).get(style.name))
        ruling = {"take": "take it", "ask": "ask the owner", "leave": "leave it"}[d.ruling]
        way = "buy" if side > 0 else "sell short"
        self.arguments = [*self.arguments[-9:], (
            f"{datetime.now(timezone.utc):%d %b %H:%M} UTC, {style.name} {way} {symbol}\n{d.text()}\nJudge: {ruling}"
        )]
        log.info("%s", self.arguments[-1].replace("\n", " | "))
        return d

    def _trade(self, symbol: str, positions: list[Position], account: Account) -> None:
        info = self._symbol(symbol)
        # A style that keeps to its own symbols is the main one there and goes first.
        for style in sorted(STYLES.values(), key=lambda s: not s.only):
            mine = [p for p in positions if p.symbol == symbol and self._style(p) is style]
            if not mine and (info is None or (style.only and symbol not in self._own(style))):
                continue
            self.terminal.watch(symbol)
            bars = self.terminal.bars(symbol, style.timeframe, style.bars)
            if not bars:
                continue
            for pos in mine:
                since = [bar for bar in bars if bar[0] + SECONDS[style.timeframe] > pos.time]
                why = leave(style, bars, pos.side, len(since))
                if why:
                    self._close(pos, info, why)
                else:
                    self._follow(style, pos, info, since)
            key = f"seen:{style.name}:{symbol}"
            # Said for the styles with symbols of their own, which trade nothing else in the meantime.
            short = bool(style.only) and not enough(style, bars)
            (self.short.add if short else self.short.discard)((style.name, symbol))
            if short:
                # MetaTrader may still be fetching the history: look again next round. Nothing is
                # said where the style would not trade anyway: switched off, paused, resting.
                if self._allowed(style, symbol) == SHORT:
                    self.telegram.send_once(
                        f"short:{style.name}:{symbol}",
                        f"{style.name.upper()} cannot trade {symbol} yet: MetaTrader 5 has only {len(bars):,} "
                        f"of the {needed(style):,} {style.timeframe} candles it needs. Scroll that chart back in "
                        "MetaTrader to load more.", 6 * 3600,
                    )
                continue
            self.telegram.forget(f"short:{style.name}:{symbol}")
            if self.store.get(key) == str(bars[-1][0]):
                continue
            # Marked before anything is sent, so one candle can never lead to two orders.
            # Also while a trade is open or a switch is off: only a candle that finishes
            # after that has ended can start the next trade.
            self.store.set(**{key: str(bars[-1][0])})
            if not mine and symbol not in self._universe(style):
                continue  # held by another style: not this one's to trade
            self._count(style, "candles")
            idle = "it held a trade there" if mine else self._allowed(style, symbol)
            if idle:
                self._count(style, "idle", "resting after losses" if idle.startswith("resting") else idle)
                continue
            plan = setup(style, bars)
            if not plan:
                continue
            self._count(style, "setups")
            how = "stopped by an error"  # unless it gets through what follows
            try:
                how = self._act(style, info, plan, bars[-1], account)
            finally:
                self._count(style, "ends", how, symbol)

    def _act(self, style: Style, info: Symbol, plan, bar: list, account: Account) -> str:
        """Take a setup, put it to the owner, or leave it. Returns which, for /why."""
        symbol = info.name
        if plan.doubt and self.off("ask"):
            return "it nearly fitted, and asking is switched off"
        if not account.connected:
            return OFFLINE_THEN
        if not account.trade_allowed:
            return LOCKED if account.locked else "MetaTrader did not let the bot trade"
        everything = self.terminal.positions()  # with what this round has opened
        if not account.hedging and any(p.symbol == symbol for p in everything):
            log.info("%s %s: skipped, this account holds one position per symbol", style.name, symbol)
            return "another trade was open on that symbol"
        ours = [p for p in everything if self._style(p)]
        note, strong, proven = "", False, True
        if self.study and not self.off("judge"):
            d = self._argue(style, symbol, plan.side)
            note, strong, proven = d.text(), d.points >= STRONG, self._proven(style, symbol)
            if d.ruling == "leave":
                self.telegram.send_once(
                    f"judge:{style.name}:{symbol}", f"{style.name.upper()} saw a setup on {symbol}, but the "
                    f"judge left it.\n{note}\nMore of the same is only listed under /why today.", 24 * 3600,
                )
                return "left by the judge"
            if d.ruling == "ask":
                if self.off("ask"):
                    return "the judge would have asked you, and asking is switched off"
                doubt = "the bear has the better argument"
                plan = dataclasses.replace(plan, doubt=f"{plan.doubt} and {doubt}" if plan.doubt else doubt)
        self.sent = False
        why = self._enter(style, info, plan, bar[4], ours, account, bar[0], note=note, strong=strong, proven=proven)
        return why.split(":")[0] or ("taken" if self.sent else ASKED)

    def _fillings(self, info: Symbol) -> list[int]:
        first = [f for f, bit in ((0, 1), (1, 2)) if info.filling & bit]
        return list(dict.fromkeys([*first, *FILLINGS]))

    def _enter(self, style, info: Symbol, plan, close: float, positions, account: Account,
               bar: int = 0, agreed: tuple | None = None, note: str = "", strong: bool = False,
               proven: bool = True) -> str:
        """Send the order, or ask the owner first if the setup breaks a rule by a little.
        `strong`: the argument about it went clearly its way. `proven`: the style made money
        here in the backtest, so that a size the owner chose counts for it. Returns why
        nothing was sent, or an empty string."""
        symbol, tag, who = info.name, f"{style.name} {info.name}", style.name.upper()

        def skip(why: str) -> str:
            log.info("%s: skipped, %s", tag, why)
            return why

        event = self._news_near()
        if event:
            self.telegram.send_once(
                f"news:{event.at:.0f}", f"No new trades around big news for the dollar: {event.title}, "
                f"{event.when()} UTC. {who} left a setup on {symbol}. To trade through news: /off news", 6 * 3600,
            )
            return skip("big news was near")
        note = f"\n{note}" if note else ""
        bid, ask = self.terminal.tick(symbol)
        price = ask if plan.side > 0 else bid
        confirmed = agreed is not None
        doubts = {"setup": plan.doubt} if plan.doubt else {}
        moved, spread = abs(price - close) / plan.stop, (ask - bid) / plan.stop
        if moved > LATE_ENTRY * NEARLY:
            return skip("the price is no longer where the signal was")
        if moved > LATE_ENTRY:
            doubts["moved"] = f"the price has already moved {moved:.0%} of the stop distance"
        if spread > self.m.max_spread * NEARLY:
            return skip("the spread is too wide")
        if spread > self.m.max_spread:
            doubts["spread"] = f"the spread is wide ({spread:.0%} of the stop distance)"
        if plan.stop - (ask - bid) < (info.stops_level + 1) * info.point:
            return skip("the stop would be nearer than the broker allows")
        sl = round(price - plan.side * plan.stop, info.digits)
        tp = round(price + plan.side * plan.target, info.digits) if plan.target else 0.0
        per_lot = self.terminal.loss_per_lot(symbol, plan.side, price, sl)
        if not per_lot:
            raise Mt5Error(f"MetaTrader could not work out the risk of a {symbol} trade")
        room = account.equity * self.s.get("max_open_risk") - self._open_risk(positions)
        volume, what, sized = self._size(style, info, per_lot, account, room, strong, proven)
        if strong and what == "skip" and sized == ROOM:
            # No room for half of the size of a strong case: it is taken as a usual one.
            strong = False
            volume, what, sized = self._size(style, info, per_lot, account, room, proven=proven)
        if what == "skip" and sized == EMPTY:
            self.telegram.send_once("empty", "There is no money in the account, so no trade can be opened. /status "
                                    "shows which account MetaTrader is signed in to.", 24 * 3600)
            return skip(EMPTY)
        if what == "skip" and sized == ROOM:
            if style.only:
                self.telegram.send_once(
                    f"room:{tag}", f"{who} skipped a signal on {symbol}: the open trades already use up "
                    "the risk the account may carry.", 3600,
                )
            return skip(ROOM)
        if what == "skip" or (what == "ask" and self.off("ask") and not confirmed):
            self.telegram.send_once(
                f"small:{tag}", f"{who} skipped a signal on {symbol}: {sized}. /sizes shows what each style "
                "would trade on gold, and /settings changes the limits.", 24 * 3600,
            )
            if what == "ask":
                return "it nearly fitted, and asking is switched off"
            return "the smallest trade the broker allows would risk too much"
        if what == "ask":
            doubts["small"] = sized
        margin = self.terminal.margin(symbol, plan.side, volume, price)
        if margin is None or margin > account.margin_free * 0.5:
            self.telegram.send_once(f"margin:{tag}", f"{who} skipped a signal on {symbol}: not enough free margin.")
            return "not enough free margin"
        way = "BUY" if plan.side > 0 else "SELL SHORT"
        risk, words = per_lot * volume, list(doubts.values())
        plain = ""  # said with a question and with a trade: why it is less than the size the owner chose for gold
        if not proven and self._asks(style, info, per_lot, account, proven=False) < self._asks(
                style, info, per_lot, account):
            # With a yes, the size is the question's: the backtest may have found more since.
            plain = (f"\nSmaller than your {self._gold_lots(symbol):g} lots"
                     + (", as the question said: the backtest had not shown" if confirmed else
                        ": the backtest has not shown") + f" that {who} makes money on {symbol}. /lessons")
        if confirmed:
            # The yes covers what the question said, not what has gone wrong since.
            new = [text for kind, text in doubts.items() if kind not in agreed[0]]
            if new:
                return "since you were asked, " + " and ".join(new)
            if risk > agreed[1] * 1.05:
                return f"the risk has grown to {risk:,.2f} {account.currency} since you were asked"
        elif doubts:
            if self.off("ask"):
                skip(words[0])
                return "it nearly fitted, and asking is switched off"
            self.asked += 1
            self.store.set(asked=str(self.asked))
            # A slow style's question may wait longer: its price moves less in that time.
            patience = max(ASK_SECONDS, SECONDS[style.timeframe] // 4)
            self.questions[self.asked] = (
                time.monotonic() + patience, style, info, plan, close, bar,
                f"{account.login}@{account.server}", (frozenset(doubts), risk), strong, proven,
                self.store.get("day"),
            )
            target = f", target {exact(tp, info)}" if tp else ""
            lapse = f"{patience // 3600} hours" if patience >= 7200 else f"{patience // 60} minutes"
            self.telegram.send(Message(
                f"{who} asks: {way} {volume:g} {symbol} at about {exact(price, info)}?\n"
                f"It asks because {' and '.join(words)}.\n"
                f"Stop-loss {exact(sl, info)}{target}, risk about {risk:,.2f} {account.currency} "
                f"({risk / account.equity:.1%} of the account){plain}{note}\n"
                f"Send /yes {self.asked} to take it or /no {self.asked} to leave it. "
                f"Without an answer it lapses in {lapse}.",
                [[("Take it", f"yes {self.asked}"), ("Leave it", f"no {self.asked}")]],
            ))
            return ""
        answer = None
        running = self.terminal.forming(symbol, style.timeframe)
        self.sent = True
        for filling in self._fillings(info):
            answer = self.terminal.open(symbol, plan.side, volume, price, sl, tp, magic(style), style.name, filling)
            if answer is None or answer.code != BAD_FILLING:
                break
        if answer is not None and answer.code in DONE:
            kept = {"risk": risk}
            if running:
                kept |= {"bar": running[0], "before": running[2 if plan.side > 0 else 3]}
            rule = self._rule(self._trails(style, symbol)[1])
            if rule:  # the owner wants the stop to follow every trade: this one from its start
                kept |= {"rule": rule, "from": 0}
            if answer.ticket:
                self._note(answer.ticket, **kept)
            target = f", target {exact(tp, info)}" if tp else ""
            size = f"\n{sized[0].upper()}{sized[1:]}." if sized and what == "take" else ""
            if strong and self._gold_lots(symbol, True) > self._gold_lots(symbol):
                size += "\nThe case is strong, so it asked for the bigger size."
            size += plain
            size += self._following(style, info, plan.side, price, sl)
            buttons = [[("Close it", f"close {answer.ticket}"), ("Stop to entry price", f"be {answer.ticket}")]]
            self.telegram.send(Message(
                f"{who} took a trade{' with your yes' if confirmed else ''}: {way} {volume:g} {symbol} "
                f"at about {exact(price, info)}\n"
                f"Stop-loss {exact(sl, info)}{target}, risk about {risk:,.2f} {account.currency} "
                f"({risk / account.equity:.1%} of the account){size}{note}", buttons if answer.ticket else (),
            ))
            return ""
        if answer is None or answer.code in UNCLEAR:
            self.telegram.send(
                f"ACTION NEEDED: no clear answer to {who}'s order ({way} {volume:g} {symbol}). If it went "
                "through, it carries its stop-loss and the bot will manage it. Check MetaTrader."
            )
            return "there was no clear answer to the order"
        if answer.code == MARKET_CLOSED:
            return skip("the market is closed")
        self.telegram.send_once(
            f"refused:{tag}", f"The broker refused {who}'s order on {symbol}: {answer.comment} ({answer.code})", 3600
        )
        return f"the broker refused the order: {answer.comment}"

    def answer(self, number: str, yes: bool) -> str:
        """The owner's /yes or /no to a question the bot asked."""
        self.questions = {n: q for n, q in self.questions.items() if q[0] > time.monotonic()}
        if not number and len(self.questions) == 1:
            number = str(next(iter(self.questions)))
        question = self.questions.get(int(number)) if number.isdecimal() else None
        if question is None:
            if not number and self.questions:
                return (f"Which one? Questions {', '.join(map(str, self.questions))} are open. Press the button "
                        f"under the question, or send /{'yes' if yes else 'no'} and its number.")
            return "There is no open question with that number. It may have lapsed."
        _until, style, info, plan, close, bar, asked_on, agreed, strong, proven, day = question
        tag = f"{style.name} {info.name}"
        if not yes:
            del self.questions[int(number)]
            self._count(style, "ends", "left at your word", info.name, day)
            return f"Left it: {tag}."
        try:
            account, everything = self.terminal.account(), self.terminal.positions()
            newest = self.terminal.bars(info.name, style.timeframe, 1)
        except Mt5Error:
            return f"MetaTrader 5 did not answer. Not taken yet: send /yes {number} again."
        if f"{account.login}@{account.server}" != asked_on:
            self.questions.clear()
            return f"Not taken ({tag}): MetaTrader is signed in to another account than when you were asked."
        self.account = account
        self._same_account(account)
        self._limits(account)
        ours = [p for p in everything if self._style(p)]
        why = self._allowed(style, info.name)
        if not newest or newest[-1][0] != bar:
            del self.questions[int(number)]
            return f"Not taken ({tag}): a new candle has finished since."
        if not why and any(p.symbol == info.name and self._style(p) is style for p in ours):
            why = "this style already holds a trade there"
        if not why and not account.hedging and any(p.symbol == info.name for p in everything):
            why = "this account holds one position per symbol"
        if not why and not (account.trade_allowed and account.connected):
            why = "MetaTrader does not let the bot trade right now"
        self.sent = False
        try:
            why = why or self._enter(style, info, plan, close, ours, account, bar, agreed, strong=strong,
                                     proven=proven)
        finally:
            if self.sent:  # never a second order from one yes
                self.questions.pop(int(number), None)
        if why and not self.sent:
            return f"Not taken ({tag}): {why}. You can send /yes {number} again until it lapses."
        if not why:
            self._count(style, "ends", "taken with your yes", info.name, day)
        return f"Not taken ({tag}): {why}." if why else f"Taking it: {tag}."

    def _close(self, pos: Position, info: Symbol | None, why: str, again: bool = True) -> str:
        """Returns what went wrong, or an empty string. `again`: the next round tries too."""
        left = pos
        for _ in range(4):
            bid, ask = self.terminal.tick(pos.symbol)
            answer = None
            for filling in self._fillings(info) if info else FILLINGS:
                answer = self.terminal.shut(left, bid if pos.side > 0 else ask, filling)
                if answer is None or answer.code != BAD_FILLING:
                    break
            if answer is None or answer.code != PARTIAL or not 0 < answer.volume < left.volume:
                break
            # The broker found takers for a part only: go on with the rest.
            left = dataclasses.replace(left, volume=round(left.volume - answer.volume, 8))
        if answer is not None and answer.code in DONE and answer.code != PARTIAL:
            log.info("Closing %s %s: %s", pos.symbol, pos.ticket, why)  # the result follows as CLOSED
            self._note(pos.ticket, why=why)
            return ""
        detail = "no answer" if answer is None else f"{answer.comment} ({answer.code})"
        if left.volume < pos.volume or (answer is not None and answer.code == PARTIAL):
            detail = f"only a part was closed, the rest is still open: {detail}"
        if again and (answer is None or answer.code != MARKET_CLOSED):
            self.telegram.send_once(
                f"close:{pos.ticket}", f"Could not close {pos.symbol} ({why}) yet: {detail}. "
                "Still trying. Its stop-loss stays with the broker.", 3600,
            )
        return detail
