"""The trading loop."""

import logging
import time
from datetime import datetime, timezone

import ccxt

from .config import Config
from .exchange import Market, Rejected, StopMissing, Unknown
from .store import Position, Store
from .strategy import position_size, signals
from .telegram import Telegram

log = logging.getLogger(__name__)
ALERT_REPEAT_SECONDS = 6 * 3600


class Engine:
    def __init__(self, cfg: Config, store: Store, market: Market, broker, telegram: Telegram):
        self.cfg = cfg
        self.store = store
        self.market = market
        self.broker = broker
        self.telegram = telegram
        self.prices: dict[str, float] = {}
        self.alerted: dict[str, float] = {}
        self.offline_since: float | None = None

    # Loop ---------------------------------------------------------------

    def run(self) -> None:
        self.telegram.send(
            f"Bot started on {self.cfg.exchange}, {self.cfg.timeframe} candles\n{self.summary()}"
        )
        while True:
            started = time.monotonic()
            self.tick()
            self.telegram.flush()
            time.sleep(max(1.0, self.cfg.poll_seconds - (time.monotonic() - started)))

    def tick(self) -> None:
        # Also manage anything still held after its symbol left the config.
        symbols = list(dict.fromkeys([*self.store.positions(), *self.cfg.symbols]))
        network_ok = True
        fresh = set()
        for symbol in symbols:
            try:
                self.prices[symbol] = self.market.price(symbol)
                fresh.add(symbol)
            except ccxt.OperationFailed as e:
                network_ok = False
                log.warning("No price for %s: %s", symbol, e)
            except Exception as e:
                self._problem(symbol, e)
        self._track_connection(network_ok)

        self._update_limits()
        for symbol in symbols:
            try:
                self._handle(symbol, symbol in fresh)
            except Unknown as e:
                self._alert_once(f"unknown:{symbol}", self._frozen_text(symbol, str(e)))
            except ccxt.OperationFailed as e:
                log.warning("%s: network problem, will retry: %s", symbol, e)
            except Exception as e:
                self._problem(symbol, e)

    def _handle(self, symbol: str, fresh: bool) -> None:
        pending = self.store.pending().get(symbol)
        if pending:
            self._alert_once(f"unknown:{symbol}", self._frozen_text(symbol, pending))
            return
        self.alerted.pop(f"unknown:{symbol}", None)

        if not fresh:
            return  # never trade on an old price
        price = self.prices[symbol]
        pos = self.store.positions().get(symbol)
        if pos:
            pos = self._protect(pos, price)

        last_closed = self._now_ms() // self.cfg.timeframe_ms - 1
        key = f"candle:{symbol}"
        if self.store.get(key) == str(last_closed):
            return
        if not pos and symbol not in self.cfg.symbols:
            return
        candles = self.market.candles(symbol, self.cfg.strategy.warmup)
        if not candles or candles[-1][0] // self.cfg.timeframe_ms != last_closed:
            return  # the exchange has not published it yet; look again next time
        if not pos and len(candles) < self.cfg.strategy.warmup:
            self._alert_once(
                f"history:{symbol}",
                f"{symbol}: only {len(candles)} of {self.cfg.strategy.warmup} candles available, "
                "not opening trades",
            )
            return

        signal = signals(candles, self.cfg.strategy)[-1]
        if pos and signal.exit:
            self._sell(pos, price, "trend ended")
        elif not pos and signal.enter:
            self._buy(symbol, price, signal.atr)
        # Saved last: if a step above fails on the network, the next tick retries it.
        self.store.set(**{key: last_closed})

    # Orders -------------------------------------------------------------

    def _buy(self, symbol: str, price: float, atr: float) -> None:
        blocked = self.entry_block()
        if blocked:
            self.telegram.send(f"Skipped a {symbol} buy signal: {blocked}")
            return
        stop = price - self.cfg.strategy.atr_stop * atr
        qty = position_size(
            self.equity(), self.store.number("cash"), price, stop, self.cfg.costs.fee, self.cfg.risk
        )
        qty = self.market.round_qty(symbol, qty, price)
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
        try:
            self.store.set_stop(pos.symbol, self.broker.place_stop(pos))
        except Rejected as e:
            # Never hold a position without a stop.
            self.telegram.send(f"{pos.symbol} stop-loss was rejected, selling now: {e}")
            self._sell(pos, price, "no stop-loss possible")
            return None
        return self.store.positions()[pos.symbol]

    def _sell(self, pos: Position, price: float, reason: str) -> None:
        try:
            fill = self.broker.sell(pos, price)
        except Rejected as e:
            note = f"sell was rejected: {e}"
            self.store.set_pending(pos.symbol, note)
            raise Unknown(note) from e
        self._closed(pos, fill, reason)

    def _closed(self, pos: Position, fill, reason: str) -> None:
        pnl = self.store.close_position(pos, fill, reason)
        self.telegram.send(
            f"SELL {pos.symbol} ({reason})\n{pos.qty:.6g} at {fill.price:,.6g}\n"
            f"{'Profit' if pnl >= 0 else 'Loss'} {pnl:+,.2f} {self.cfg.quote} "
            f"({pnl / pos.cost * 100:+.2f}%)\nEquity {self.equity():,.2f} {self.cfg.quote}"
        )

    # Risk limits --------------------------------------------------------

    def equity(self) -> float:
        held = self.store.positions().values()
        return self.store.number("cash") + sum(
            p.qty * self.prices.get(p.symbol, p.entry) for p in held
        )

    def entry_block(self) -> str:
        """Why new buys are not allowed right now, or an empty string."""
        if self.store.get("halted"):
            return self.store.get("halted")
        floor = self.store.number("day_start") * (1 - self.cfg.risk.daily_loss_limit)
        if self.equity() <= floor:
            return "daily loss limit reached, buying again after 00:00 UTC"
        return ""

    def _update_limits(self) -> None:
        if any(symbol not in self.prices for symbol in self.store.positions()):
            return  # equity is not known yet
        equity = self.equity()
        today = datetime.fromtimestamp(self._now_ms() / 1000, timezone.utc).date().isoformat()
        if self.store.get("day") != today:
            first_run = not self.store.get("day")
            before = self.store.number("day_start")
            self.store.set(day=today, day_start=repr(equity))
            if not first_run:
                change = equity - before
                self.telegram.send(
                    f"Daily summary: {change:+,.2f} {self.cfg.quote} "
                    f"({change / before * 100:+.2f}%)\n{self.summary()}"
                )
        peak = max(self.store.number("peak"), equity)
        self.store.set(peak=repr(peak))
        if not self.store.get("halted") and equity <= peak * (1 - self.cfg.risk.max_drawdown):
            self.store.set(halted="maximum drawdown reached")
            self.telegram.send(
                f"HALTED: equity {equity:,.2f} is {(1 - equity / peak) * 100:.1f}% below its peak. "
                "No new buys. Open positions keep their stop-loss.\n"
                "To continue, run: python -m bot resume"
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
        frozen = self.store.pending()
        for p in self.store.positions().values():
            price = self.prices.get(p.symbol)
            now = f", now {price:,.6g}" if price else ""
            lines.append(f"Holding {p.qty:.6g} {p.symbol} from {p.entry:,.6g}{now}, stop {p.stop:,.6g}")
        lines += [f"FROZEN {symbol}: {note}" for symbol, note in frozen.items()]
        if self.store.get("halted"):
            lines.append(f"New buys are off: {self.store.get('halted')}")
        return "\n".join(lines)

    def _frozen_text(self, symbol: str, note: str) -> str:
        return (
            f"ACTION NEEDED: {symbol} is frozen ({note}).\n"
            "It may have no stop-loss. The bot will not touch it until you check your orders on the exchange and run: "
            f"python -m bot resolve {symbol}"
        )

    def _track_connection(self, ok: bool) -> None:
        now = time.monotonic()
        if not ok and self.offline_since is None:
            self.offline_since = now
        elif ok and self.offline_since is not None:
            minutes = (now - self.offline_since) / 60
            self.offline_since = None
            if minutes >= 5:
                self.telegram.send(f"Exchange connection is back after {minutes:.0f} minutes")
        elif not ok and now - self.offline_since > 300:
            self._alert_once("offline", "Exchange unreachable for over 5 minutes, still retrying")

    def _problem(self, symbol: str, error: Exception) -> None:
        log.error("%s failed", symbol, exc_info=error)
        self._alert_once(
            f"error:{symbol}:{type(error).__name__}",
            f"Error on {symbol}: {type(error).__name__}: {str(error)[:300]}",
        )

    def _alert_once(self, key: str, text: str) -> None:
        now = time.monotonic()
        if key not in self.alerted or now - self.alerted[key] > ALERT_REPEAT_SECONDS:
            self.alerted[key] = now
            self.telegram.send(text)

    @staticmethod
    def _now_ms() -> int:
        return int(time.time() * 1000)
