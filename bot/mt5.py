"""The MetaTrader 5 mode: three styles trade gold and the crypto pairs that moved most,
on the account MetaTrader is signed in to. Switches are set from Telegram.

MetaTrader keeps the positions, each with its stop-loss, so they stay protected while
this PC is off. The bot's own ledger only holds the switches, the risk limits and which
candle each style has already acted on."""

import json
import logging
import math
import os
import time
from datetime import datetime, timezone

from .config import Config
from .store import Store
from .styles import STYLES, Style, enough, leave, setup
from .telegram import Telegram
from .terminal import BAD_FILLING, DONE, FILLINGS, MARKET_CLOSED, UNCLEAR
from .terminal import Account, Mt5Error, Position, Symbol

log = logging.getLogger(__name__)
MAGIC = 5152000  # a position's "magic number" tells whose it is: this plus the style's place
MOVERS_SECONDS = 4 * 3600
OUTAGE_SECONDS = 300
LATE_ENTRY = 0.5  # no entry once the price has run this share of the stop distance already
NEARLY = 1.5  # a limit broken by less than this factor is put to the owner as a question
ASK_SECONDS = 600
SCAN_SECONDS = 600  # how often the window shows what each style is doing
DRAWDOWN = "maximum drawdown reached"
HELP = """Commands:
/status - account, open trades and switches
/on NAME, /off NAME - NAME is nitro, moderate, sniper, ema, gold, crypto, a symbol such as BTCUSD, or all
/pause, /resume - stop or allow all new trades
/yes N, /no N - answer question N about a setup that nearly fits
/off ask - never ask: skip setups that break a rule (/on ask to be asked again)
Switching something off stops new trades only. Open trades keep their stop-loss."""


def magic(style: Style) -> int:
    return MAGIC + list(STYLES).index(style.name) + 1


class Mt5Bot:
    def __init__(self, cfg: Config, store: Store, terminal, telegram: Telegram):
        self.cfg, self.m = cfg, cfg.mt5
        self.store, self.terminal, self.telegram = store, terminal, telegram
        self.names: dict[str, Symbol] = {}  # the broker's symbols by the name in config.toml
        self.movers: list[str] = []
        self.movers_at = 0.0
        self.offset: int | None = None  # the next Telegram update to read
        self.down_since: float | None = None
        self.account: Account | None = None
        self.blocked = ""  # why this account may not be traded at all
        self.questions: dict[int, tuple] = {}  # nearly-right setups waiting for a yes or no
        self.asked = 0
        self.scan_at = 0.0
        self.sent = False  # an order went out during the last _enter
        self.movers_tries = 0

    # Loop ---------------------------------------------------------------

    def run(self) -> None:
        while True:
            started = time.monotonic()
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
        if not account.connected:
            self.telegram.send_once(
                "offline", "MetaTrader 5 has lost its connection to the broker. "
                "Open trades keep their stop-loss there."
            )
        elif not account.trade_allowed:
            self.telegram.send_once(
                "algo", 'MetaTrader 5 does not let the bot trade. Turn on the "Algo Trading" '
                "button in its toolbar. Open trades keep their stop-loss."
            )
        else:
            self.telegram.forget("algo")
            self.telegram.forget("offline")
        positions = [p for p in self.terminal.positions() if self._style(p)]
        self._report_closed(positions)
        self._limits(account)
        if not self.names:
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

    def _same_account(self, account: Account) -> None:
        """MetaTrader may be signed in to another account than last time, or than at the
        start. Limits and records belong to one account, and real money needs a yes."""
        name = f"{account.login}@{account.server}"
        if self.store.get("account") != name:
            self.questions.clear()
            if self.store.get("account"):
                self.telegram.send(
                    f"MetaTrader 5 is now signed in to {'REAL' if account.real else 'demo'} account "
                    f"{account.login} on {account.server}. The risk limits count afresh from here."
                )
            self.store.set(account=name, day="", loss_day="", peak="0.0", halted="", tickets="{}")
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
        """Brokers add their own endings, such as XAUUSD.s or BTCUSD-ECN."""
        offered = [s for s in self.terminal.symbols() if s.tradable]
        own = [n for style in STYLES.values() for n in style.only if n != "gold"]
        for want in dict.fromkeys([self.m.gold, *self.m.crypto, *own]):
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
        best = sorted(moves, key=lambda name: -abs(moves[name]))[: self.m.movers]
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
                allowed_updates=["message"],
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
            message = update.get("message") or {}
            if str((message.get("chat") or {}).get("id")) != self.telegram.chat_id:
                continue
            text = str(message.get("text") or "")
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
        if verb == "status":
            return self.status()
        if verb in ("yes", "no"):
            return self.answer(names[0] if names else "", verb == "yes")
        if verb == "pause":
            if not self.store.get("halted"):
                self.store.set(halted="paused by you")
            return "No new trades. Open trades keep their stop-loss. To continue: /resume"
        if verb == "resume":
            if self.store.get("halted") == DRAWDOWN and self.account:
                self.store.set(peak=repr(self.account.equity))
            self.store.set(halted="")
            late = self.store.get("loss_day") == self._today()
            return "Resumed, but no new trades today: daily loss limit." if late else "New trades are on."
        if verb in ("on", "off") and names:
            known = {*STYLES, "gold", "crypto", "ask"} | {s.name.lower() for s in self.names.values()}
            if names == ["all"]:
                names = [*STYLES, "gold", "crypto", *(n for n in known - {"ask"} if self.off(n))]
            unknown = [n for n in names if n not in known]
            if unknown:
                return f"I do not know {', '.join(unknown)}.\n{HELP}"
            self.store.set(**{f"off:{n}": "1" if verb == "off" else "" for n in names})
            return f"Switched {verb}: {', '.join(dict.fromkeys(names))}\n{self.switches()}"
        return HELP

    def switches(self) -> str:
        def state(name: str) -> str:
            return f"{name} {'OFF' if self.off(name) else 'on'}"

        gold = self.names.get(self.m.gold)
        assets = [state("gold") + (f" ({gold.name})" if gold else " (not offered)"), state("crypto")]
        singles = [s.name for s in self.names.values() if self.off(s.name)]
        lines = [
            "Styles: " + ", ".join(state(name) for name in STYLES),
            "Asking you about setups that nearly fit: " + ("OFF" if self.off("ask") else "on"),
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
                for p in held
            ]
            free = [n for n in universe if n not in {p.symbol for p in held}]
            a = self.account
            taken = set() if a is None or a.hedging else {p.symbol for p in everything}
            stopped = "MetaTrader does not let the bot trade" if a and not (a.trade_allowed and a.connected) else ""
            looking = [n for n in free if not stopped and n not in taken and not self._allowed(style, n)]
            if looking:
                parts.append("looking for a trade on " + ", ".join(looking))
            whys = {}
            for n in free:
                if n not in looking:
                    why = stopped or ("another trade is open there" if n in taken else self._allowed(style, n))
                    whys.setdefault(why, []).append(n)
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
            self.store.set(day=today, day_start=repr(equity))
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
            self.store.set(halted=DRAWDOWN)
            self.telegram.send(
                f"HALTED: equity {equity:,.2f} is {(1 - equity / peak) * 100:.1f}% below its peak. "
                "No new trades. Open trades keep their stop-loss.\nTo continue, send /resume"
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
        known = json.loads(self.store.get("tickets", "{}"))
        now = {str(p.ticket): f"{self._style(p).name} {p.symbol} {'long' if p.side > 0 else 'short'}"
               for p in positions}
        for ticket, what in known.items():
            if ticket in now:
                continue
            ended = self.terminal.outcome(int(ticket))
            if ended is None:  # MetaTrader has not booked it yet: look again next round
                now[ticket] = what
                continue
            profit, why = ended
            currency = self.account.currency if self.account else ""
            self.telegram.send(f"CLOSED {what}: {profit:+,.2f} {currency} ({why})")
        if now != known:
            self.store.set(tickets=json.dumps(now))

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
                held = sum(1 for bar in bars if bar[0] > pos.time)
                why = leave(style, bars, pos.side, held)
                if why:
                    self._close(pos, info, why)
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
                self._enter(style, info, plan, bars[-1][4], ours, account, bars[-1][0])

    def _fillings(self, info: Symbol) -> list[int]:
        first = [f for f, bit in ((0, 1), (1, 2)) if info.filling & bit]
        return list(dict.fromkeys([*first, *FILLINGS]))

    def _enter(self, style, info: Symbol, plan, close: float, positions, account: Account,
               bar: int = 0, agreed: tuple | None = None) -> str:
        """Send the order, or ask the owner first if the setup breaks a rule by a little.
        Returns why nothing was sent, or an empty string."""
        symbol, tag = info.name, f"{style.name} {info.name}"

        def skip(why: str) -> str:
            log.info("%s: skipped, %s", tag, why)
            return why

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
                    f"room:{tag}", f"Skipped a {tag} signal: the open trades already use up the "
                    "risk the account may carry.", 3600,
                )
            return skip("the open trades use up the risk the account may carry")
        step = info.volume_step or info.volume_min
        volume = min(math.floor(min(budget, room) / per_lot / step + 1e-9) * step, info.volume_max)
        volume = round(volume, 8)
        if volume < info.volume_min or volume <= 0:
            least = per_lot * info.volume_min
            if least > budget * NEARLY or least > room or (self.off("ask") and not confirmed):
                self.telegram.send_once(
                    f"small:{tag}", f"Skipped a {tag} signal: the smallest trade the broker allows "
                    f"would risk more than the bot may ({min(budget, room):,.2f} {account.currency}).",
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
            self.telegram.send_once(f"margin:{tag}", f"Skipped a {tag} signal: not enough free margin.")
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
            self.questions[self.asked] = (
                time.monotonic() + ASK_SECONDS, style, info, plan, close, bar,
                f"{account.login}@{account.server}", (frozenset(doubts), risk),
            )
            target = f", target {tp:g}" if tp else ""
            self.telegram.send(
                f"{style.name.upper()} asks: {way} {volume:g} {symbol} at about {price:g}?\n"
                f"It nearly fits, but {' and '.join(words)}.\n"
                f"Stop-loss {sl:g}{target}, risk about {per_lot * volume:,.2f} {account.currency}\n"
                f"Send /yes {self.asked} to take it or /no {self.asked} to leave it. "
                f"Without an answer it lapses in {ASK_SECONDS // 60} minutes."
            )
            return ""
        answer = None
        self.sent = True
        for filling in self._fillings(info):
            answer = self.terminal.open(symbol, plan.side, volume, price, sl, tp, magic(style), style.name, filling)
            if answer is None or answer.code != BAD_FILLING:
                break
        if answer is not None and answer.code in DONE:
            target = f", target {tp:g}" if tp else ""
            who = f"{style.name.upper()} took a trade" + (" with your yes" if confirmed else "")
            self.telegram.send(
                f"{who}: {way} {volume:g} {symbol} at about {price:g}\n"
                f"Stop-loss {sl:g}{target}, risk about {per_lot * volume:,.2f} {account.currency}"
            )
            return ""
        if answer is None or answer.code in UNCLEAR:
            self.telegram.send(
                f"ACTION NEEDED: no clear answer to a {tag} order ({way} {volume:g}). If it went "
                "through, it carries its stop-loss and the bot will manage it. Check MetaTrader."
            )
            return "there was no clear answer to the order"
        if answer.code == MARKET_CLOSED:
            return skip("the market is closed")
        self.telegram.send_once(
            f"refused:{tag}", f"The broker refused a {tag} order: {answer.comment} ({answer.code})", 3600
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

    def _close(self, pos: Position, info: Symbol | None, why: str) -> None:
        bid, ask = self.terminal.tick(pos.symbol)
        answer = None
        for filling in self._fillings(info) if info else FILLINGS:
            answer = self.terminal.shut(pos, bid if pos.side > 0 else ask, filling)
            if answer is None or answer.code != BAD_FILLING:
                break
        if answer is not None and answer.code in DONE:
            log.info("Closing %s %s: %s", pos.symbol, pos.ticket, why)  # the result follows as CLOSED
        elif answer is None or answer.code != MARKET_CLOSED:  # tried again next round
            detail = "no answer" if answer is None else f"{answer.comment} ({answer.code})"
            self.telegram.send_once(
                f"close:{pos.ticket}", f"Could not close {pos.symbol} ({why}) yet: {detail}. "
                "Still trying. Its stop-loss stays with the broker.", 3600,
            )
