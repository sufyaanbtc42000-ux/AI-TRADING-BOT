"""The trading loop."""

import logging
import os
import time
from datetime import datetime, timezone

import ccxt

from .config import Config
from .exchange import CLOCK_TOLERANCE_MS, Market, Rejected, StopMissing, Unknown
from .store import Fill, Position, Store
from .strategy import position_size, signals
from .telegram import Telegram

log = logging.getLogger(__name__)
SPARE_CANDLES = 50  # so that a few missing candles do not stop trading
OUTAGE_SECONDS = 300
LATE_CANDLE_SECONDS = 900
ACCOUNT_CHECK_SECONDS = 3600
CLOCK_CHECK_SECONDS = 3600
STOP_ATTEMPTS = 3
SAME_PRESS_SECONDS = 2  # a double tap on Ctrl+C, or a key held down, counts as one press
WAIT_NOTE = b"Stopping when this step is done. Press Ctrl+C again to stop at once.\r\n"
DRAWDOWN = "maximum drawdown reached"
DAILY_LOSS = "daily loss limit reached, buying again after 00:00 UTC"
CLI = r".venv\Scripts\python -m bot"  # how the README tells the user to run commands


class Engine:
    clock_ms = 0  # added to this PC's clock while it differs from the exchange's

    def __init__(self, cfg: Config, store: Store, market: Market, broker, telegram: Telegram):
        self.cfg = cfg
        self.store = store
        self.market = market
        self.broker = broker
        self.telegram = telegram
        self.prices: dict[str, float] = {}
        self.outage_since: float | None = None
        self.no_buys = "the risk limits have not been checked yet"
        self.no_buys_since: float | None = None
        self.clock_check_at = 0.0
        self.account_check_at = 0.0
        self.working = False  # in the middle of a round
        self.stop_asked: float | None = None  # when Ctrl+C was pressed in the middle of a round
        self.cancelled: dict[str, str | None] = {}  # stop orders that a sale may have cancelled
        self.missing: dict[str, int] = {}  # the first candle that an empty answer left out

    # Loop ---------------------------------------------------------------

    def run(self) -> None:
        self._fetch_prices(list(self.store.positions()))
        self.telegram.send_once(
            "started",
            f"Bot started on {self.cfg.exchange}, {self.cfg.timeframe} candles\n{self.summary()}",
        )
        while True:
            started = time.monotonic()
            self.working = True
            try:
                self.tick()
                self.telegram.forget("error:Main loop")
            except Exception as e:  # a bad minute must not end the bot
                self._problem("Main loop", e)
            finally:
                self.working = False
            if self.stop_asked is not None:  # Ctrl+C was pressed during that round
                raise KeyboardInterrupt
            self.telegram.flush()
            time.sleep(max(1.0, self.cfg.poll_seconds - (time.monotonic() - started)))

    def ctrl_c(self) -> bool:
        """Ctrl+C in the middle of a round waits for the round to end, so that no order is
        left half done. Returns whether the bot has to wait: not if it is pressed again."""
        if not self.working:
            return False
        now = time.monotonic()
        if self.stop_asked is None:
            self.stop_asked = now
            try:  # not print(): this can run in the middle of another print
                os.write(1, WAIT_NOTE)
            except OSError:
                pass
        return now - self.stop_asked < SAME_PRESS_SECONDS

    def unprotected(self) -> list[str]:
        """Pairs that may have no stop-loss on the exchange right now."""
        if not self.cfg.live:
            return []
        bare = [
            p.symbol
            for p in self.store.positions().values()
            if not p.stop_id or p.stop_id == self.cancelled.get(p.symbol)
        ]
        return list(dict.fromkeys([*bare, *self.store.pending()]))

    def tick(self) -> None:
        # Every round while the clock is off, so that the offset goes as soon as it is set right.
        if Engine.clock_ms or time.monotonic() >= self.clock_check_at:
            self._check_clock()
        # Also manage anything still held after its symbol left the config.
        symbols = list(dict.fromkeys([*self.store.positions(), *self.cfg.symbols]))
        errors = self._fetch_prices(symbols)
        if self.cfg.live and time.monotonic() >= self.account_check_at:
            self._check_account(errors)
        frozen = self.store.pending()
        for symbol in symbols:
            if symbol not in frozen:  # so that a new freeze is announced at once
                self.telegram.forget(f"frozen:{symbol}")

        def each(step) -> None:
            for symbol in symbols:
                pending = self.store.pending().get(symbol)
                if pending:
                    errors[symbol] = Unknown(pending)
                elif symbol not in errors:  # never trade on an old price
                    try:
                        step(symbol)
                    except Exception as e:
                        errors[symbol] = e

        # Stops first: one that filled while the PC was off changes what the bot is worth.
        each(self._check_stop)
        self.no_buys = self._limits(errors)
        if not self.no_buys:
            self.no_buys_since = None
        elif self.no_buys_since is None:
            self.no_buys_since = time.monotonic()
        each(self._decide)

        for symbol in symbols:
            self._report(symbol, errors.get(symbol))
        self._track_outage(errors)

    def _fetch_prices(self, symbols: list[str]) -> dict[str, Exception]:
        errors: dict[str, Exception] = {}
        for symbol in symbols:
            try:
                self.prices[symbol] = self.market.price(symbol)
            except Exception as e:
                errors[symbol] = e
                self.prices.pop(symbol, None)  # an old price must not pass for today's
        return errors

    def _check_stop(self, symbol: str) -> None:
        pos = self.store.positions().get(symbol)
        if pos:
            self._protect(pos, self.prices[symbol])

    def _decide(self, symbol: str) -> None:
        """Act on the newest finished candle, once."""
        price = self.prices[symbol]
        pos = self.store.positions().get(symbol)
        last_closed = self.last_closed(self.cfg)
        key = f"candle:{symbol}"
        handled = self.store.get(key)
        if handled == "skip":  # "resolve" settled this pair by hand, so its signal is used up
            self.store.set(**{key: last_closed})
            return
        if handled == str(last_closed):
            return
        if not pos and symbol not in self.cfg.symbols:
            return
        warmup = self.cfg.strategy.warmup
        candles = self.market.candles(symbol, warmup + SPARE_CANDLES, self._now_ms())
        step = self.cfg.timeframe_ms
        if not candles or candles[-1][0] // step != last_closed:
            # The exchange has not published it yet: look again next time. How late it is
            # counts from the close of the first candle that is missing.
            first = self.missing.setdefault(symbol, last_closed)
            if candles:
                first = min(candles[-1][0] // step + 1, last_closed)
            late = (self._now_ms() - (first + 1) * step) / 1000
            if late > LATE_CANDLE_SECONDS:
                self.telegram.send_once(
                    f"late:{symbol}",
                    f"{symbol}: the exchange has sent no new {self.cfg.timeframe} candle for "
                    f"{late / 60:.0f} minutes, so no buy or sell signals. Stop-losses still work.",
                )
            return
        self.missing.pop(symbol, None)
        self.telegram.forget(f"late:{symbol}")
        if not pos and len(candles) < warmup:
            self.telegram.send_once(
                f"history:{symbol}",
                f"{symbol}: only {len(candles)} of {warmup} candles available, "
                "not opening trades",
            )
            return

        signal = signals(candles, self.cfg.strategy)[-1]
        if pos and signal.exit:
            self._sell(pos, price, "trend ended")
        elif not pos and signal.enter:
            if self._limits_briefly_unknown():
                return  # usually over within a minute: look at this signal again then
            # Saved before the order goes out. Whatever becomes of it, even after a
            # power cut or a "resolve", this signal must not buy a second time.
            self.store.set(**{key: last_closed})
            try:
                self._buy(symbol, price, signal.atr)
            except Exception:
                if symbol not in self.store.pending() and symbol not in self.store.positions():
                    self.store.set(**{key: handled})  # nothing was sent: try again next time
                raise
        # Saved last: if a step above fails on the network, the next tick retries it.
        self.store.set(**{key: last_closed})

    # Orders -------------------------------------------------------------

    def _buy(self, symbol: str, price: float, atr: float) -> None:
        blocked = self.entry_block()
        if blocked:
            self.telegram.send(f"Skipped a {symbol} buy signal: {blocked}")
            return
        self.market.refresh()  # buy by today's rounding rules
        stop = price - self.cfg.strategy.atr_stop * atr
        qty = position_size(
            self.equity(), self.store.number("cash"), price, stop, self.cfg.costs.fee, self.cfg.risk
        )
        # Checked at the stop price, so that the stop-loss order is large enough too.
        qty = self.market.round_qty(symbol, qty, stop)
        if qty <= 0:
            self.telegram.send(f"Skipped a {symbol} buy signal: below the minimum order size")
            return
        try:
            fill = self.broker.buy(symbol, qty, price)
        except Rejected as e:
            self.telegram.send(f"{symbol} buy did not go through: {e}")
            return
        pos = self.store.open_position(symbol, fill, stop)
        self.telegram.send(
            f"BUY {symbol}\n{pos.qty:.6g} at {pos.entry:,.6g} = {pos.cost:,.2f} {self.cfg.quote}\n"
            f"Stop-loss {stop:,.6g} ({(stop / pos.entry - 1) * 100:.1f}%)"
        )
        self._protect(pos, price)

    def _protect(self, pos: Position, price: float) -> Position | None:
        """Make sure the stop is in place. Returns None if the position closed."""
        if pos.stop_id:
            try:
                fill = self.broker.check_stop(pos, price)
            except StopMissing:
                log.warning("Stop for %s is gone, placing a new one", pos.symbol)
                self.store.set_stop(pos.symbol, None)
                pos = self.store.positions()[pos.symbol]
            else:
                if fill:
                    self._closed(pos, fill, "stop-loss hit")
                    return None
                return pos

        for attempt in range(STOP_ATTEMPTS):
            if attempt:
                time.sleep(2)  # the coins just bought may not have settled yet
            if attempt == 1:
                self._refresh_market()  # or the exchange has changed its rounding rules
            try:
                self.store.set_stop(pos.symbol, self.broker.place_stop(pos))
                return self.store.positions()[pos.symbol]
            except Rejected as e:
                reason = str(e)
                log.warning("%s", reason)
        # Never hold a position without a stop.
        self.telegram.send_once(
            f"nostop:{pos.symbol}", f"{pos.symbol} stop-loss was refused, selling now: {reason}"
        )
        self._sell(pos, price, "no stop-loss possible")
        return None

    def _sell(self, pos: Position, price: float, reason: str) -> None:
        self.cancelled[pos.symbol] = pos.stop_id  # the broker cancels it before it sells
        try:
            fill = self.broker.sell(pos, price)
        except Rejected as e:
            note = f"sell was rejected: {e}"
            self.store.set_pending(pos.symbol, note)
            raise Unknown(note) from e
        self._closed(pos, fill, reason)

    def _closed(self, pos: Position, fill: Fill, reason: str) -> None:
        pnl = self.store.close_position(pos, fill, reason)
        self.telegram.send(
            f"SELL {pos.symbol} ({reason})\n{pos.qty:.6g} at {fill.price:,.6g}\n"
            f"{'Profit' if pnl >= 0 else 'Loss'} {pnl:+,.2f} {self.cfg.quote} "
            f"({pnl / pos.cost * 100:+.2f}%)\nEquity {self.equity():,.2f} {self.cfg.quote}"
        )

    # Risk limits --------------------------------------------------------

    def _held_value(self) -> float:
        held = self.store.positions().values()
        return sum(p.qty * self.prices.get(p.symbol, p.entry) for p in held)

    def equity(self) -> float:
        return self.store.number("cash") + self._held_value()

    def entry_block(self) -> str:
        """Why new buys are not allowed right now, or an empty string."""
        if self.no_buys:
            return self.no_buys
        self._drawdown()  # a sale earlier in this round may have reached the limit
        if self.store.get("halted"):
            return self.store.get("halted")
        if self._daily_loss_hit():
            return DAILY_LOSS
        return ""

    def _daily_loss_hit(self) -> bool:
        """True from the moment the day's loss reaches the limit until the day ends."""
        day = self.store.get("day")
        floor = self.store.number("day_start") * (1 - self.cfg.risk.daily_loss_limit)
        if self.store.get("loss_day") != day and self.equity() <= floor:
            self.store.set(loss_day=day)
        return bool(day) and self.store.get("loss_day") == day

    def _limits_briefly_unknown(self) -> bool:
        since = self.no_buys_since
        return since is not None and time.monotonic() - since < OUTAGE_SECONDS

    def _limits(self, errors: dict[str, Exception]) -> str:
        """Apply the risk limits. Returns why new buys must wait, if they could not be applied."""
        for symbol in self.store.positions():
            # Its stop-loss may have sold it already, so what the bot is worth is not known.
            if symbol in errors and not isinstance(errors[symbol], Unknown):
                return f"the bot holds {symbol} and cannot check it right now"
        try:
            reason = self._update_limits()
            self.telegram.forget("error:Risk limits")
            return reason
        except Exception as e:  # positions must still be looked after
            self._problem("Risk limits", e)
            return "the risk limits could not be checked"

    def _update_limits(self) -> str:
        """Roll the day over and apply the drawdown halt. Returns why it could not, if so."""
        for symbol in self.store.positions():
            if symbol not in self.prices:
                return f"the bot holds {symbol} and cannot get its price"
        money = self.cfg.quote
        equity = self.equity()
        today = self.today()
        last_day = self.store.get("day")
        if last_day != today:
            before = self.store.number("day_start")
            self.store.set(day=today, day_start=repr(equity))
            if last_day:
                change = equity - before
                percent = f" ({change / before * 100:+.2f}%)" if before > 0 else ""
                self.telegram.send(
                    f"Summary since {last_day}: {change:+,.2f} {money}{percent}\n{self.summary()}"
                )
                self._refresh_market()
        self._daily_loss_hit()
        self._drawdown()
        return ""

    def _drawdown(self) -> None:
        """Stop new buys once equity has fallen too far below its highest point."""
        money = self.cfg.quote
        equity = self.equity()
        # "halted" is read first: "resume" clears it and the peak at the same time.
        halted = self.store.get("halted")
        self.store.raise_peak(equity)
        peak = self.store.number("peak")
        # Also while paused by the user: one "resume" then lifts both.
        if halted != DRAWDOWN and equity <= peak * (1 - self.cfg.risk.max_drawdown):
            self.store.set(halted=DRAWDOWN)
            if equity > 0:
                what = f"equity {equity:,.2f} is {(1 - equity / peak) * 100:.1f}% below its peak"
                how = f"To continue, run: {CLI} resume"
            else:  # only after capital was lowered below what the open positions cost
                what = f"the money the bot may use is used up (equity {equity:,.2f} {money})"
                how = (
                    "To trade again, raise capital in config.toml, restart the bot and run: "
                    f"{CLI} resume"
                )
            self.telegram.send(
                f"HALTED: {what}. No new buys. Open positions keep their stop-loss.\n{how}"
            )

    # Reporting ----------------------------------------------------------

    def summary(self) -> str:
        equity, initial = self.equity(), self.store.number("initial")
        count, wins, pnl = self.store.trade_stats()
        lines = [
            f"Equity {equity:,.2f} {self.cfg.quote} "
            f"({(equity / initial - 1) * 100:+.2f}% since start)",
            f"Closed trades: {count}, {wins} won, {pnl:+,.2f} {self.cfg.quote}",
        ]
        for p in self.store.positions().values():
            price = self.prices.get(p.symbol)
            now = f", now {price:,.6g}" if price else ""
            stop = f"stop {p.stop:,.6g}"
            if self.cfg.live and not p.stop_id:  # there it is an order on the exchange
                stop += " (not confirmed on the exchange)"
            lines.append(f"Holding {p.qty:.6g} {p.symbol} from {p.entry:,.6g}{now}, {stop}")
        lines += [f"FROZEN {symbol}: {note}" for symbol, note in self.store.pending().items()]
        if self.store.get("halted"):
            lines.append(f"New buys are off: {self.store.get('halted')}")
        elif self.store.get("loss_day") == self.today():
            lines.append(f"New buys are off: {DAILY_LOSS}")
        return "\n".join(lines)

    def _report(self, symbol: str, error: Exception | None) -> None:
        if isinstance(error, Unknown):
            self.telegram.send_once(
                f"frozen:{symbol}",
                f"ACTION NEEDED: {symbol} is frozen ({error}).\n"
                "It may have no stop-loss. The bot will not touch it until you check your orders "
                f"on the exchange and run: {CLI} resolve {symbol}",
            )
            return
        if isinstance(error, ccxt.OperationFailed):
            log.warning("%s: will retry: %s", symbol, error)
            if isinstance(error, ccxt.InvalidNonce):  # usually this PC's clock
                self._refresh_market()
        elif error:
            self._problem(symbol, error)
        else:  # so that the same trouble is reported at once if it comes back
            self.telegram.forget(f"error:{symbol}")
            self.telegram.forget(f"nostop:{symbol}")

    def _track_outage(self, errors: dict[str, Exception]) -> None:
        """Say so if the exchange cannot be used for a while, and when it is back."""
        failed = {s: e for s, e in errors.items() if isinstance(e, ccxt.OperationFailed)}
        now = time.monotonic()
        if not failed:
            if self.outage_since is not None and now - self.outage_since >= OUTAGE_SECONDS:
                minutes = (now - self.outage_since) / 60
                self.telegram.send(f"The exchange is working again after {minutes:.0f} minutes")
            self.outage_since = None
            self.telegram.forget("outage")
            return
        if self.outage_since is None:
            self.outage_since = now
        if now - self.outage_since >= OUTAGE_SECONDS:
            minutes = (now - self.outage_since) / 60
            text = (
                f"The exchange has not been working for {', '.join(failed)} "
                f"for {minutes:.0f} minutes. Still retrying."
            )
            held = self.store.positions().values()
            bare = [p.symbol for p in held if not p.stop_id]
            if bare:
                text += f"\nNo stop-loss in place right now: {', '.join(bare)}"
            # A stop that was being cancelled for a sale when the trouble began may be gone.
            unseen = [p.symbol for p in held if p.stop_id and p.symbol in failed and self.cfg.live]
            if unseen:
                text += (
                    "\nThe bot cannot see its stop-loss orders right now. Check on the "
                    f"exchange that one is still open for: {', '.join(unseen)}"
                )
            error = str(next(iter(failed.values())))[:300]
            self.telegram.send_once("outage", f"{text}\nLast error: {error}")

    def _refresh_market(self) -> None:
        try:
            self.market.refresh()
        except Exception as e:
            log.warning("Could not refresh the exchange's rules: %s", e)
        self._check_clock()

    def _check_account(self, errors: dict[str, Exception]) -> None:
        """While no coin is held, nothing else needs the API key. Without this look,
        a key that stopped working would go unnoticed until the next buy signal."""
        try:
            self.broker.free()
        except ccxt.OperationFailed as e:
            errors["the account"] = e  # reported like any other outage, and tried again
            if isinstance(e, ccxt.InvalidNonce):  # usually this PC's clock
                self._refresh_market()
        except Exception as e:
            self.telegram.send_once(
                "account",
                "The exchange does not let the bot use its account, so it cannot trade: "
                f"{type(e).__name__}: {str(e)[:300]}\nCheck the API key. "
                "The bot carries on by itself once it works.",
            )
        else:
            self.telegram.forget("account")
            self.account_check_at = time.monotonic() + ACCOUNT_CHECK_SECONDS

    def _check_clock(self) -> None:
        """Candles close by the exchange's clock, so follow it if this PC's is wrong."""
        try:
            error = self.market.clock_error()
        except Exception as e:
            log.warning("Could not compare this PC's clock with the exchange's: %s", e)
            return
        self.clock_check_at = time.monotonic() + CLOCK_CHECK_SECONDS
        error = error or 0  # an exchange that does not tell its time: nothing to go by
        Engine.clock_ms = error if abs(error) > CLOCK_TOLERANCE_MS else 0
        if Engine.clock_ms:
            seconds = abs(error) / 1000
            size = f"{seconds:.0f} seconds" if seconds < 120 else f"{seconds / 60:.0f} minutes"
            self.telegram.send_once(
                "clock",
                f"This PC's clock is {size} {'slow' if error > 0 else 'fast'}. The bot goes "
                "by the exchange's clock for now. Turn on automatic time in the Windows settings.",
            )
        else:
            self.telegram.forget("clock")

    def _problem(self, where: str, error: Exception) -> None:
        log.error("%s failed", where, exc_info=error)
        self.telegram.send_once(
            f"error:{where}:{type(error).__name__}",
            f"Error, {where}: {type(error).__name__}: {str(error)[:300]}",
        )

    @staticmethod
    def _now_ms() -> int:
        return int(time.time() * 1000) + Engine.clock_ms

    @classmethod
    def today(cls) -> str:
        """The date in UTC: the bot's trading days end at 00:00 UTC."""
        return datetime.fromtimestamp(cls._now_ms() / 1000, timezone.utc).date().isoformat()

    @classmethod
    def last_closed(cls, cfg: Config) -> int:
        """Number of the newest finished candle."""
        return cls._now_ms() // cfg.timeframe_ms - 1
