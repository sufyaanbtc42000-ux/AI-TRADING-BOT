"""The MetaTrader 5 mode: four styles trade gold and the crypto pairs that moved most,
on the account MetaTrader is signed in to. Switches are set from Telegram.

MetaTrader keeps the positions, each with its stop-loss, so they stay protected while
this PC is off. The bot's own ledger only holds the switches, the risk limits and which
candle each style has already acted on."""

import dataclasses
import faulthandler
import json
import logging
import math
import os
import sys
import time
from datetime import datetime, timezone

from .config import Config
from .judge import debate
from .mt5test import (HIGHER, HIGHER_BARS, LATE_ENTRY, MOVERS, MOVERS_SECONDS, SECONDS, biggest, longer_trend,
                      trailed)
from .store import Store
from .styles import STYLES, Style, enough, leave, setup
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
EXTRAS = ("ask", "judge", "trail")  # switches that are not about what is traded
HELP = """Commands:
/menu - buttons for all of this
/status - account, open trades, and what each style is looking for
/profit - results per style
/daily - results per day
/trades - the last ten trades
/close NAME - close open trades at once: a symbol, gold, crypto, a style, a trade's number, or all
/lessons - what the backtest on your broker's prices showed
/why - the last arguments for and against a trade
/backtest - run that backtest again now (it also runs by itself every week)
/switches - buttons to turn things on and off
/on NAME, /off NAME - NAME is nitro, moderate, sniper, ema, gold, crypto, a symbol such as BTCUSD, or all
/off ask - never ask about setups that nearly fit
/off judge - take every setup without an argument about it
/off trail - never move a stop-loss
/pause, /resume - stop or allow all new trades
/yes N, /no N - answer question N
Switching something off stops new trades only. Open trades keep their stop-loss."""
MENU = [
    [("Status", "status"), ("Profit", "profit"), ("Daily", "daily")],
    [("Trades", "trades"), ("Lessons", "lessons"), ("Why", "why")],
    [("Switches", "switches"), ("Pause", "pause"), ("Resume", "resume")],
]
PHONE_MENU = {
    "menu": "All buttons", "status": "Account and open trades", "profit": "Results per style",
    "daily": "Results per day", "trades": "The last ten trades", "lessons": "What the backtest showed",
    "why": "The last arguments", "switches": "Turn things on and off", "close": "Close a trade",
    "pause": "No new trades", "resume": "Allow new trades", "help": "All commands",
}


def magic(style: Style) -> int:
    return MAGIC + list(STYLES).index(style.name) + 1


def counts(note: dict, first: list, side: int) -> bool:
    """Whether the candle a trade began in may move its stop-loss: only if the price went
    further in it after the trade was opened than it had before. That is not known, so no,
    for a trade whose order this program did not see through."""
    if "before" not in note:
        return False
    if first[0] != note["bar"]:
        return first[0] > note["bar"]  # a later candle, which the trade has seen all of
    return ((first[2] if side > 0 else first[3]) - note["before"]) * side > 0


def watch_over(seconds: float) -> None:
    """End the whole program unless this is called again in time: it then hangs in a call that
    MetaTrader never answers. start-mt5.bat starts it again."""
    faulthandler.dump_traceback_later(seconds, exit=True, file=sys.__stderr__)


class Mt5Bot:
    def __init__(self, cfg: Config, store: Store, terminal, telegram: Telegram, study=None):
        self.cfg, self.m, self.study = cfg, cfg.mt5, study
        self.store, self.terminal, self.telegram = store, terminal, telegram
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
        self.live: dict[str, tuple[int, int, float]] | None = None  # each style's own record
        self.curious = False  # the owner asked for a backtest and waits for its result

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
        self.account = account = self.terminal.account()
        self._same_account(account)
        self._learn(account)  # before anything is traded, also in the first round
        self._connection(account.connected)
        if account.connected and not account.trade_allowed:
            self.telegram.send_once(
                "algo", 'MetaTrader 5 does not let the bot trade. Turn on the "Algo Trading" '
                "button in its toolbar. Open trades keep their stop-loss."
            )
        elif account.connected:
            self.telegram.forget("algo")
        positions = [p for p in self.terminal.positions() if self._style(p)]
        self._report_closed(positions)
        self._limits(account)
        if not self.names or time.monotonic() >= self.movers_at:
            self._find_symbols()
        if time.monotonic() >= self.movers_at:
            self._pick_movers()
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
            self.telegram.send_once(
                "offline", "MetaTrader 5 has had no connection to the broker for 5 minutes. No new "
                "trades until it is back. Open trades keep their stop-loss at the broker. Check the "
                "PC's internet connection."
            )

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
                    f"untested:{account.server}", f"The styles have not been tested on the prices of {account.server} "
                    f"yet. A test runs now in the background, for up to half an hour. Until it is done the bot {until}.",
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
        name = f"{account.login}@{account.server}"
        if self.store.get("account") != name:
            # The drawdown was the other account's. A pause is the owner's and stays.
            halted = PAUSED if self.store.get("paused") or self.store.get("halted") == PAUSED else ""
            self.questions.clear()
            self.telegram.sent_at.clear()  # what was said about the other account may be news here
            if self.store.get("account"):
                self.telegram.send(
                    f"MetaTrader 5 is now signed in to {'REAL' if account.real else 'demo'} account "
                    f"{account.login} on {account.server}. The risk limits count afresh from here."
                    + (" New trades stay off until you send /resume." if halted else "")
                )
            self.store.set(account=name, day="", loss_day="", peak="0.0", halted=halted, tickets="{}",
                           notes="{}", closes="{}")
            self.store.clear("losses:", "cool:")
            self.live = None
            # Another broker has its own names for the symbols, and its own smallest sizes.
            self.names, self.movers, self.movers_at, self.movers_tries = {}, [], 0.0, 0
        accepted = os.getenv("I_ACCEPT_LIVE_TRADING_RISK", "").strip().lower() == "yes"
        self.blocked = "" if accepted or not account.real else "real account without your yes"
        if self.blocked:
            self.telegram.send_once(
                "real", "MetaTrader 5 is signed in to a REAL account. No new trades until .env "
                "contains I_ACCEPT_LIVE_TRADING_RISK=yes and the bot is started again."
            )
        else:
            self.telegram.forget("real")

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
            return "" if symbol in self._own(style) else "not one of its symbols"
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
        for update in updates:
            self.offset = update["update_id"] + 1
            pressed = update.get("callback_query") or {}
            message = pressed.get("message") or update.get("message") or {}
            if str((message.get("chat") or {}).get("id")) != self.telegram.chat_id:
                continue
            text = "/" + str(pressed.get("data") or "") if pressed else str(message.get("text") or "")
            if pressed:
                try:  # stops the button's waiting sign
                    self.telegram.call("answerCallbackQuery", callback_query_id=pressed.get("id"))
                except Exception as e:
                    log.warning("Could not answer a button (%s)", type(e).__name__)
            if not text.startswith("/"):
                continue  # ordinary chat, not a command
            try:
                self.telegram.send(self.command(text))
            except Exception as e:
                log.exception("Command failed")
                self.telegram.send(f"That did not work: {type(e).__name__}: {str(e)[:200]}")

    def command(self, text: str) -> str:
        words = text.strip().lstrip("/").split()
        if not words:
            return HELP
        verb, names = words[0].lower().split("@")[0], [w.lower() for w in words[1:]]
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
            return "\n\n".join(self.arguments[-5:]) or "No setup has been argued about since the bot started."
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
        if verb in ("yes", "no"):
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
            known = {*STYLES, "gold", "crypto", *EXTRAS} | {s.name.lower() for s in self.names.values()}
            if names == ["all"]:
                names = [*STYLES, "gold", "crypto", *(n for n in known - set(EXTRAS) if self.off(n))]
            unknown = [n for n in names if n not in known]
            if unknown:
                return f"I do not know {', '.join(unknown)}.\n{HELP}"
            self.store.set(**{f"off:{n}": "1" if verb == "off" else "" for n in names})
            if verb == "on":  # also ends a rest after losses
                self.store.clear(*(f"cool:{n}:" for n in names if n in STYLES))
            said = f"Switched {verb}: {', '.join(dict.fromkeys(names))}\n{self.switches()}"
            return Message(said, self.switchboard().buttons)
        return HELP

    def switchboard(self) -> Message:
        """Every switch as a button that turns it over."""
        def button(name: str) -> tuple[str, str]:
            off = self.off(name)
            return f"{name}: {'OFF' if off else 'on'}", f"{'on' if off else 'off'} {name}"

        rows = [[*map(button, list(STYLES)[:2])], [*map(button, list(STYLES)[2:])],
                [button("gold"), button("crypto")], [button(name) for name in EXTRAS]]
        return Message("Press one to turn it over.", rows)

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
        lines.append(f"Total: {self._money(sum(c.profit for c in closed))} from {len(closed)} trades")
        open_now = [p for p in self.terminal.positions() if self._style(p)]
        if open_now:
            lines.append(f"Open now: {self._money(sum(p.profit for p in open_now))} in {len(open_now)} trades")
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
            return {"all", str(p.ticket), p.symbol.lower(), group} | wants

        by, where = {n for n in names if n in STYLES}, {n for n in names if n not in STYLES}
        wanted = [p for p in ours if (not by or self._style(p).name in by) and (not where or places(p) & where)]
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
            + ", trailing stops where the backtest favours them: " + ("OFF" if self.off("trail") else "on"),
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
            lines.append(f"{kind} account {a.login} on {a.server}: equity {a.equity:,.2f} {a.currency}")
            day = self.store.number("day_start")
            if day:
                lines.append(f"Today: {self._money(a.equity - day)}")
        try:
            everything = self.terminal.positions()
            ours = [p for p in everything if self._style(p)]
        except Mt5Error as e:
            everything = ours = []
            lines.append(f"Open trades unknown: {e}")
        gold = self.names.get(self.m.gold)
        for style in STYLES.values():
            universe = self._own(style) if style.only else [*([gold.name] if gold else []), *self.movers]
            held = [p for p in ours if self._style(p) is style]
            parts = [
                f"holds {p.symbol} {'long' if p.side > 0 else 'short'} {p.volume:g} from {p.price:g}, stop {p.sl:g}"
                + (f", now {self._money(p.profit)}" if p.profit else "") for p in held
            ]
            free = [n for n in universe if n not in {p.symbol for p in held}]
            a = self.account
            taken = set() if a is None or a.hedging else {p.symbol for p in everything}
            stopped = "MetaTrader does not let the bot trade" if a and not (a.trade_allowed and a.connected) else ""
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
        waiting = [str(n) for n, q in self.questions.items() if q[0] > time.monotonic()]
        if waiting:
            lines.append("Waiting for your /yes or /no on question " + ", ".join(waiting))
        if self.store.get("halted"):
            lines.append(f"New trades are off: {self.store.get('halted')}")
        elif self.store.get("loss_day") == self._today():
            lines.append("New trades are off: daily loss limit, until 00:00 UTC")
        return "\n".join([*lines, *([self.switches()] if switches else [])])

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
            self.store.set(day=today, day_start=repr(equity), closes="{}")
        risk = self.cfg.risk
        if self.store.get("loss_day") != today and equity <= self.store.number("day_start") * (
            1 - risk.daily_loss_limit
        ):
            self.store.set(loss_day=today)
            self.telegram.send(
                f"Daily loss limit reached (equity {equity:,.2f} {account.currency}). "
                "No new trades until 00:00 UTC. Open trades keep their stop-loss."
            )
        halted = self.store.get("halted")
        if self.store.number("peak") < equity:
            self.store.set(peak=repr(equity))
        peak = self.store.number("peak")
        if halted != DRAWDOWN and equity <= peak * (1 - risk.max_drawdown):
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
        self.telegram.send(
            f"Daily report for {self.store.get('day')}: {done}.\nEquity {account.equity:,.2f} {account.currency} "
            f"({self._money(account.equity - self.store.number('day_start'))} since that day began)."
        )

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
                why = "trailing stop"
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
            self.telegram.send(
                f"CLOSED {what}: {profit:+,.2f} {currency} ({why})\n"
                f"Today so far: {closes['sum']:+,.2f} {currency} from {closes['n']} closed trade"
                + ("" if closes["n"] == 1 else "s")
            )
            self._rest(what, profit)
        if now != known:
            self.store.set(tickets=json.dumps(now))

    def _rest(self, what: str, profit: float) -> None:
        """After several losses in a row on one symbol, a style leaves it alone for a while."""
        name, symbol = what.rsplit(" ", 1)[0].split(" ", 1)
        key = f"losses:{name}:{symbol}"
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
        """What the bot keeps about an open trade: how far the candle it began in had gone by
        then, how far its first stop was, whether the stop follows the price, whether it has
        moved, and why the bot closed the trade."""
        notes = json.loads(self.store.get("notes") or "{}")
        note = notes.setdefault(str(ticket), {})
        if news:
            note.update(news)
            self.store.set(notes=json.dumps(notes))
        return note

    def _follow(self, style: Style, pos: Position, info: Symbol | None, since: list) -> None:
        """Move the stop-loss behind a trade in profit, where the backtest says that pays.
        That is settled while the trade is new, because the backtest only knows trades that
        were followed from their start. `since` holds the candles finished since then."""
        note = self._note(pos.ticket)
        if "trail" not in note:
            lesson = self._lesson(style, pos.symbol)
            stop = (pos.price - pos.sl) * pos.side if pos.sl else 0
            note = self._note(pos.ticket, first=stop, trail=bool(
                len(since) <= 1 and stop > 0 and lesson and lesson.trail_helps))
        if note["trail"] and self.off("trail"):
            note = self._note(pos.ticket, trail=False)
        followed = since if since and counts(note, since[0], pos.side) else since[1:]
        if info is None or not note["trail"] or not followed:
            return
        best = max(b[2] for b in followed) if pos.side > 0 else min(b[3] for b in followed)
        sl = round(trailed(pos.side, pos.price, note["first"], best, pos.sl), info.digits)
        if (sl - pos.sl) * pos.side < info.point:
            return
        bid, ask = self.terminal.tick(pos.symbol)
        room = (bid - sl) if pos.side > 0 else (sl - ask)
        if room <= 0:
            self._close(pos, info, "trailing stop")
            return
        if room < (info.stops_level + 1) * info.point:
            return  # nearer than the broker allows: tried again next round
        answer = self.terminal.move_stop(pos, sl)
        if answer is not None and answer.code in DONE:
            self._note(pos.ticket, moved=True)
            self.telegram.send(f"{style.name.upper()} moved the stop-loss of {pos.symbol} from {pos.sl:g} to {sl:g}")
        else:
            log.warning("Could not move the stop of %s: %s", pos.symbol, answer.comment if answer else "no answer")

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
            if style.bars > 1000 and len(bars) > 1 and not enough(style, bars):
                # MetaTrader may still be fetching the history: look again next round.
                self.telegram.send_once(
                    f"short:{style.name}:{symbol}",
                    f"{style.name.upper()} cannot trade {symbol} yet: MetaTrader 5 has only {len(bars)} "
                    f"of the {style.bars} {style.timeframe} candles it needs. Scroll that chart back in "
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
            if mine or self._allowed(style, symbol):
                continue
            plan = setup(style, bars)
            if plan and plan.doubt and self.off("ask"):
                continue
            if plan and account.trade_allowed and account.connected:
                everything = self.terminal.positions()  # with what this round has opened
                if not account.hedging and any(p.symbol == symbol for p in everything):
                    log.info("%s %s: skipped, this account holds one position per symbol", style.name, symbol)
                    continue
                ours = [p for p in everything if self._style(p)]
                note = ""
                if self.study and not self.off("judge"):
                    d = self._argue(style, symbol, plan.side)
                    note = d.text()
                    if d.ruling == "leave":
                        self.telegram.send_once(
                            f"judge:{style.name}:{symbol}", f"{style.name.upper()} saw a setup on {symbol}, but the "
                            f"judge left it.\n{note}\nMore of the same is only listed under /why today.", 24 * 3600,
                        )
                        continue
                    if d.ruling == "ask":
                        if self.off("ask"):
                            continue
                        doubt = "the bear has the better argument"
                        plan = dataclasses.replace(plan, doubt=f"{plan.doubt} and {doubt}" if plan.doubt else doubt)
                self._enter(style, info, plan, bars[-1][4], ours, account, bars[-1][0], note=note)

    def _fillings(self, info: Symbol) -> list[int]:
        first = [f for f, bit in ((0, 1), (1, 2)) if info.filling & bit]
        return list(dict.fromkeys([*first, *FILLINGS]))

    def _enter(self, style, info: Symbol, plan, close: float, positions, account: Account,
               bar: int = 0, agreed: tuple | None = None, note: str = "") -> str:
        """Send the order, or ask the owner first if the setup breaks a rule by a little.
        Returns why nothing was sent, or an empty string."""
        symbol, tag, who = info.name, f"{style.name} {info.name}", style.name.upper()

        def skip(why: str) -> str:
            log.info("%s: skipped, %s", tag, why)
            return why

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
        budget = account.equity * getattr(self.m, f"risk_{style.name}")
        room = account.equity * self.m.max_open_risk - self._open_risk(positions)
        if room < budget * 0.5:  # the open trades already carry what the account may risk
            if style.only:
                self.telegram.send_once(
                    f"room:{tag}", f"{who} skipped a signal on {symbol}: the open trades already use up "
                    "the risk the account may carry.", 3600,
                )
            return skip("the open trades use up the risk the account may carry")
        step = info.volume_step or info.volume_min
        volume = min(math.floor(min(budget, room) / per_lot / step + 1e-9) * step, info.volume_max)
        volume = round(volume, 8)
        if volume < info.volume_min or volume <= 0:
            least = per_lot * info.volume_min
            if least > budget * NEARLY or least > room or (self.off("ask") and not confirmed):
                self.telegram.send_once(
                    f"small:{tag}", f"{who} skipped a signal on {symbol}: the smallest trade the broker allows "
                    f"would risk {least:,.2f} {account.currency}, and it may only risk {min(budget, room):,.2f}.",
                    24 * 3600,
                )
                return "the smallest trade the broker allows would risk too much"
            volume = info.volume_min
            doubts["small"] = (
                f"the smallest trade the broker allows risks {least:,.2f} {account.currency}, "
                f"more than the {budget:,.2f} this style may"
            )
        margin = self.terminal.margin(symbol, plan.side, volume, price)
        if margin is None or margin > account.margin_free * 0.5:
            self.telegram.send_once(f"margin:{tag}", f"{who} skipped a signal on {symbol}: not enough free margin.")
            return "not enough free margin"
        way = "BUY" if plan.side > 0 else "SELL SHORT"
        risk, words = per_lot * volume, list(doubts.values())
        if confirmed:
            # The yes covers what the question said, not what has gone wrong since.
            new = [text for kind, text in doubts.items() if kind not in agreed[0]]
            if new:
                return "since you were asked, " + " and ".join(new)
            if risk > agreed[1] * 1.05:
                return f"the risk has grown to {risk:,.2f} {account.currency} since you were asked"
        elif doubts:
            if self.off("ask"):
                return skip(words[0])
            self.asked += 1
            self.store.set(asked=str(self.asked))
            self.questions[self.asked] = (
                time.monotonic() + ASK_SECONDS, style, info, plan, close, bar,
                f"{account.login}@{account.server}", (frozenset(doubts), risk),
            )
            target = f", target {tp:g}" if tp else ""
            self.telegram.send(Message(
                f"{who} asks: {way} {volume:g} {symbol} at about {price:g}?\n"
                f"It asks because {' and '.join(words)}.\n"
                f"Stop-loss {sl:g}{target}, risk about {per_lot * volume:,.2f} {account.currency}{note}\n"
                f"Send /yes {self.asked} to take it or /no {self.asked} to leave it. "
                f"Without an answer it lapses in {ASK_SECONDS // 60} minutes.",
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
            if running and answer.ticket:
                self._note(answer.ticket, bar=running[0], before=running[2 if plan.side > 0 else 3])
            target = f", target {tp:g}" if tp else ""
            self.telegram.send(
                f"{who} took a trade{' with your yes' if confirmed else ''}: {way} {volume:g} {symbol} at about {price:g}\n"
                f"Stop-loss {sl:g}{target}, risk about {per_lot * volume:,.2f} {account.currency}{note}"
            )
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
        question = self.questions.get(int(number)) if number.isdigit() else None
        if question is None:
            return "There is no open question with that number. It may have lapsed."
        _until, style, info, plan, close, bar, asked_on, agreed = question
        tag = f"{style.name} {info.name}"
        if not yes:
            del self.questions[int(number)]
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
            why = why or self._enter(style, info, plan, close, ours, account, bar, agreed)
        finally:
            if self.sent:  # never a second order from one yes
                self.questions.pop(int(number), None)
        if why and not self.sent:
            return f"Not taken ({tag}): {why}. You can send /yes {number} again until it lapses."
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
