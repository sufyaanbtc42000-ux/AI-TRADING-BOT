"""The MetaTrader 5 mode: three styles trade gold and the crypto pairs that moved most,
on the account MetaTrader is signed in to. Switches are set from Telegram.

MetaTrader keeps the positions, each with its stop-loss, so they stay protected while
this PC is off. The bot's own ledger only holds the switches, the risk limits and which
candle each style has already acted on."""

import json
import logging
import math
import time
from datetime import datetime, timezone

from .config import Config
from .store import Store
from .styles import BARS, STYLES, Style, leave, setup
from .telegram import Telegram
from .terminal import BAD_FILLING, DONE, FILLINGS, MARKET_CLOSED, UNCLEAR
from .terminal import Account, Mt5Error, Position, Symbol

log = logging.getLogger(__name__)
MAGIC = 5152000  # a position's "magic number" tells whose it is: this plus the style's place
MOVERS_SECONDS = 4 * 3600
OUTAGE_SECONDS = 300
LATE_ENTRY = 0.5  # no entry once the price has run this share of the stop distance already
DRAWDOWN = "maximum drawdown reached"
HELP = """Commands:
/status - account, open trades and switches
/on NAME, /off NAME - NAME is nitro, moderate, sniper, gold, crypto, a symbol such as BTCUSD, or all
/pause, /resume - stop or allow all new trades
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
        if self.down_since and time.monotonic() - self.down_since >= OUTAGE_SECONDS:
            self.telegram.send("MetaTrader 5 answers again.")
        self.down_since = None
        self.telegram.forget("outage")
        if not account.trade_allowed:
            self.telegram.send_once(
                "algo", 'MetaTrader 5 does not let the bot trade. Turn on the "Algo Trading" '
                "button in its toolbar. Open trades keep their stop-loss."
            )
        else:
            self.telegram.forget("algo")
        positions = [p for p in self.terminal.positions() if self._style(p)]
        self._report_closed(positions)
        self._limits(account)
        if not self.names:
            self._find_symbols()
        if time.monotonic() >= self.movers_at:
            self._pick_movers()
        held = {p.symbol for p in positions}
        wanted = [self.names[self.m.gold].name] if self.m.gold in self.names else []
        for symbol in dict.fromkeys([*held, *wanted, *self.movers]):
            try:
                self._trade(symbol, positions, account)
                self.telegram.forget(f"symbol:{symbol}")
            except Mt5Error as e:
                log.warning("%s", e)
                self.telegram.send_once(f"symbol:{symbol}", f"{symbol}: {str(e)[:300]}", 3600 * 6)
        self._report_closed([p for p in self.terminal.positions() if self._style(p)])

    # Symbols -------------------------------------------------------------

    def _find_symbols(self) -> None:
        """Brokers add their own endings, such as XAUUSD.s or BTCUSD-ECN."""
        offered = [s for s in self.terminal.symbols() if s.tradable]
        for want in [self.m.gold, *self.m.crypto]:
            fits = [s for s in offered if s.name.upper().startswith(want.upper())]
            if fits:
                self.names[want] = min(fits, key=lambda s: len(s.name))
        if self.m.gold not in self.names:
            self.telegram.send_once("nogold", f"Your broker offers no symbol named {self.m.gold}.")

    def _symbol(self, name: str) -> Symbol | None:
        return next((s for s in self.names.values() if s.name == name), None)

    def _pick_movers(self) -> None:
        """The crypto pairs that moved most, up or down, over the last 24 hours."""
        moves = {}
        for want in self.m.crypto:
            symbol = self.names.get(want)
            if not symbol:
                continue
            try:
                self.terminal.watch(symbol.name)
                bars = self.terminal.bars(symbol.name, "1h", 25)
            except Mt5Error as e:
                log.warning("%s", e)
                continue
            if len(bars) >= 25 and bars[0][4] > 0:
                moves[symbol.name] = bars[-1][4] / bars[0][4] - 1
        if not moves and self.m.crypto and self.m.movers:
            return  # nothing to go by: keep the list and look again next round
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
        if self.store.get("halted"):
            return self.store.get("halted")
        if self.store.get("loss_day") == self._today():
            return "daily loss limit"
        if self.off(style.name) or self.off(group) or self.off(symbol):
            return "switched off"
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
            updates = reply.get("result") or [] if reply.get("ok") else []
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
            try:
                self.telegram.send(self.command(str(message.get("text") or "")))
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
            known = {*STYLES, "gold", "crypto"} | {s.name.lower() for s in self.names.values()}
            if names == ["all"]:
                names = [*STYLES, "gold", "crypto", *(n for n in known if self.off(n))]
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
            "Assets: " + ", ".join(assets),
            "Crypto movers now: " + (", ".join(self.movers) or "none"),
        ]
        if singles:
            lines.append("Switched off one by one: " + ", ".join(singles))
        return "\n".join(lines)

    def status(self) -> str:
        lines = []
        if self.account:
            a = self.account
            kind = "REAL" if a.real else "demo"
            lines.append(f"{kind} account {a.login} on {a.server}: equity {a.equity:,.2f} {a.currency}")
        try:
            for p in self.terminal.positions():
                style = self._style(p)
                if style:
                    way = "long" if p.side > 0 else "short"
                    lines.append(f"{style.name} {p.symbol} {way} {p.volume:g} from {p.price:g}, stop {p.sl:g}")
        except Mt5Error as e:
            lines.append(f"Open trades unknown: {e}")
        if self.store.get("halted"):
            lines.append(f"New trades are off: {self.store.get('halted')}")
        elif self.store.get("loss_day") == self._today():
            lines.append("New trades are off: daily loss limit, until 00:00 UTC")
        return "\n".join([*lines, self.switches()])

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
        for style in STYLES.values():
            mine = [p for p in positions if p.symbol == symbol and self._style(p) is style]
            if not mine and (info is None or self._allowed(style, symbol)):
                continue
            self.terminal.watch(symbol)
            bars = self.terminal.bars(symbol, style.timeframe, BARS)
            if not bars:
                continue
            for pos in mine:
                held = sum(1 for bar in bars if bar[0] > pos.time)
                why = leave(style, bars, pos.side, held)
                if why:
                    self._close(pos, info, why)
            key = f"seen:{style.name}:{symbol}"
            if mine or self._allowed(style, symbol) or self.store.get(key) == str(bars[-1][0]):
                continue
            plan = setup(style, bars)
            # Marked before anything is sent: one candle can never lead to two orders.
            self.store.set(**{key: str(bars[-1][0])})
            if plan and account.trade_allowed:
                everything = self.terminal.positions()  # with what this round has opened
                if not account.hedging and any(p.symbol == symbol for p in everything):
                    log.info("%s %s: skipped, this account holds one position per symbol", style.name, symbol)
                    continue
                ours = [p for p in everything if self._style(p)]
                self._enter(style, info, plan, bars[-1][4], ours, account)

    def _fillings(self, info: Symbol) -> list[int]:
        first = [f for f, bit in ((0, 1), (1, 2)) if info.filling & bit]
        return list(dict.fromkeys([*first, *FILLINGS]))

    def _enter(self, style, info: Symbol, plan, close: float, positions, account: Account) -> None:
        symbol, tag = info.name, f"{style.name} {info.name}"
        bid, ask = self.terminal.tick(symbol)
        price = ask if plan.side > 0 else bid
        if (price - close) * plan.side > plan.stop * LATE_ENTRY:
            log.info("%s: skipped, the price has already run too far", tag)
            return
        if ask - bid > plan.stop * self.m.max_spread:
            log.info("%s: skipped, the spread is too wide", tag)
            return
        if plan.stop < (info.stops_level + 1) * info.point:
            log.info("%s: skipped, the stop would be nearer than the broker allows", tag)
            return
        sl = round(price - plan.side * plan.stop, info.digits)
        tp = round(price + plan.side * plan.target, info.digits) if plan.target else 0.0
        per_lot = self.terminal.loss_per_lot(symbol, plan.side, price, sl)
        if not per_lot:
            raise Mt5Error(f"MetaTrader could not work out the risk of a {symbol} trade")
        budget = account.equity * getattr(self.m, f"risk_{style.name}")
        room = account.equity * self.m.max_open_risk - self._open_risk(positions)
        if room < budget * 0.5:  # the open trades already carry what the account may risk
            log.info("%s: skipped, the open trades use up the risk the account may carry", tag)
            return
        step = info.volume_step or info.volume_min
        volume = min(math.floor(min(budget, room) / per_lot / step + 1e-9) * step, info.volume_max)
        volume = round(volume, 8)
        if volume < info.volume_min or volume <= 0:
            self.telegram.send_once(
                f"small:{tag}", f"Skipped a {tag} signal: the smallest trade the broker allows "
                f"would risk more than the bot may ({min(budget, room):,.2f} {account.currency}).",
                24 * 3600,
            )
            return
        margin = self.terminal.margin(symbol, plan.side, volume, price)
        if margin is None or margin > account.margin_free * 0.5:
            self.telegram.send_once(f"margin:{tag}", f"Skipped a {tag} signal: not enough free margin.")
            return
        answer = None
        for filling in self._fillings(info):
            answer = self.terminal.open(symbol, plan.side, volume, price, sl, tp, magic(style), style.name, filling)
            if answer is None or answer.code != BAD_FILLING:
                break
        way = "BUY" if plan.side > 0 else "SELL SHORT"
        if answer is not None and answer.code in DONE:
            target = f", target {tp:g}" if tp else ""
            self.telegram.send(
                f"{way} {volume:g} {symbol} at about {price:g} ({style.name})\n"
                f"Stop-loss {sl:g}{target}, risk about {per_lot * volume:,.2f} {account.currency}"
            )
        elif answer is None or answer.code in UNCLEAR:
            self.telegram.send(
                f"ACTION NEEDED: no clear answer to a {tag} order ({way} {volume:g}). If it went "
                "through, it carries its stop-loss and the bot will manage it. Check MetaTrader."
            )
        elif answer.code == MARKET_CLOSED:
            log.info("%s: the market is closed", tag)
        else:
            self.telegram.send_once(
                f"refused:{tag}", f"The broker refused a {tag} order: {answer.comment} ({answer.code})", 3600
            )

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
