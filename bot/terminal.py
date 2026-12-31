"""The link to the MetaTrader 5 program on this PC. Everything the bot asks of it goes
through this file, so that the rest can be tested without MetaTrader."""

import statistics
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# MetaTrader's own numbers for them
TIMEFRAMES = {"1m": 1, "15m": 15, "1h": 16385, "4h": 16388, "1d": 16408, "1w": 32769}
PARTIAL = 10010
DONE = (10008, 10009, PARTIAL)  # placed, done, done in part
UNCLEAR = (10012, 10031)  # timed out, no connection: the order may or may not have gone through
MARKET_CLOSED = 10018
BAD_FILLING = 10030
FILLINGS = (0, 1, 2)  # fill or kill, immediate or cancel, return
TICK_SECONDS = 60  # how long to wait for one symbol's ticks


class Mt5Error(Exception):
    """MetaTrader could not do what was asked. The bot tries again in its next round."""


@dataclass(frozen=True)
class Account:
    login: int
    server: str
    currency: str
    equity: float
    margin_free: float
    real: bool  # False for a demo account
    hedging: bool  # several positions per symbol can be open side by side
    trade_allowed: bool  # the "Algo Trading" button is on and the broker allows it
    connected: bool = True  # MetaTrader has its line to the broker
    balance: float = 0.0
    credit: float = 0.0  # a bonus from the broker: part of the equity, but not the owner's money
    locked: bool = False  # the button is on, and still no program may trade on this account
    contest: bool = False  # neither a demo account nor real money: a competition


@dataclass(frozen=True)
class Symbol:
    name: str
    tradable: bool
    volume_min: float
    volume_step: float
    volume_max: float
    digits: int
    point: float
    stops_level: int  # the nearest a stop may be to the price, in points
    filling: int  # which ways of filling an order the broker accepts, as bits


@dataclass(frozen=True)
class Position:
    ticket: int
    symbol: str
    side: int  # +1 bought, -1 sold short
    volume: float
    price: float
    sl: float
    tp: float
    magic: int
    time: int  # when it was opened, in the broker's clock, as the candles are
    profit: float = 0.0  # so far


@dataclass(frozen=True)
class Answer:
    code: int
    comment: str
    volume: float = 0.0  # lots that were traded
    ticket: int = 0  # the order's number, which is also that of the position it opens


@dataclass(frozen=True)
class Costs:
    """What the broker takes, as shares of the price. Commission is not in it."""

    spread: float  # between buying and selling
    long: float = 0.0  # financing for each night a bought position is held; below 0 is paid by you
    short: float = 0.0


@dataclass(frozen=True)
class Closed:
    ticket: int
    symbol: str
    side: int
    magic: int
    profit: float
    time: int  # when it closed, on the broker's clock


class Terminal:
    def __init__(self):
        try:
            import MetaTrader5  # only exists on Windows
        except ImportError:
            raise Mt5Error(
                "The MetaTrader5 package is not installed. Run setup-mt5.bat first. "
                "It only works on Windows."
            ) from None
        self.mt5 = MetaTrader5
        self.connected = False

    def _fail(self, what: str):
        self.connected = False
        raise Mt5Error(f"{what}: {self.mt5.last_error()}")

    def connect(self) -> None:
        if not self.connected and not self.mt5.initialize():
            self._fail("Cannot reach MetaTrader 5. Start it and sign in to your account")
        self.connected = True

    def close(self) -> None:
        self.mt5.shutdown()
        self.connected = False

    def account(self) -> Account:
        self.connect()
        a, t = self.mt5.account_info(), self.mt5.terminal_info()
        if a is None or t is None:
            self._fail("MetaTrader 5 is not signed in to an account")
        return Account(
            a.login, a.server, a.currency, a.equity, a.margin_free,
            real=a.trade_mode == self.mt5.ACCOUNT_TRADE_MODE_REAL,
            hedging=a.margin_mode == self.mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING,
            trade_allowed=bool(t.trade_allowed and a.trade_allowed and a.trade_expert),
            connected=bool(t.connected), balance=a.balance, credit=float(getattr(a, "credit", 0.0) or 0.0),
            locked=bool(t.trade_allowed and not (a.trade_allowed and a.trade_expert)),
            contest=a.trade_mode == getattr(self.mt5, "ACCOUNT_TRADE_MODE_CONTEST", 1),
        )

    def symbols(self) -> list[Symbol]:
        found = self.mt5.symbols_get()
        if not found:  # empty while MetaTrader signs in to another broker
            self._fail("Could not read the list of symbols")
        full = self.mt5.SYMBOL_TRADE_MODE_FULL
        return [
            Symbol(s.name, s.trade_mode == full, s.volume_min, s.volume_step, s.volume_max,
                   s.digits, s.point, s.trade_stops_level, s.filling_mode)
            for s in found
        ]

    def watch(self, symbol: str) -> None:
        """Prices only arrive for symbols shown in MetaTrader's Market Watch."""
        if not self.mt5.symbol_select(symbol, True):
            self._fail(f"Could not add {symbol} to the Market Watch")

    def bars(self, symbol: str, timeframe: str, count: int) -> list[list[float]]:
        """Finished candles, oldest first: [time, open, high, low, close]."""
        rates = self.mt5.copy_rates_from_pos(symbol, TIMEFRAMES[timeframe], 1, count)
        if rates is None:
            self._fail(f"No {timeframe} candles for {symbol}")
        return [[int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])] for r in rates]

    def forming(self, symbol: str, timeframe: str) -> list[float] | None:
        """The candle that is still running, as far as it has come, or None if there is none."""
        rates = self.mt5.copy_rates_from_pos(symbol, TIMEFRAMES[timeframe], 0, 1)
        if rates is None or not len(rates):
            return None
        r = rates[0]
        return [int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])]

    def most_bars(self) -> int:
        """How many candles MetaTrader hands out at most: "Max. bars in chart" in its options."""
        info = self.mt5.terminal_info()
        if info is None:
            self._fail("No answer from MetaTrader 5")
        return info.maxbars if info.maxbars > 0 else 10**9

    def costs(self, symbol: str) -> Costs:
        """The spread is measured on ticks from each of the last 24 trading hours, because
        candles only keep their lowest one."""
        mt5, info = self.mt5, self.mt5.symbol_info(symbol)
        hours = mt5.copy_rates_from_pos(symbol, TIMEFRAMES["1h"], 1, 24)
        if info is None or hours is None or not len(hours):
            self._fail(f"Could not read the costs of {symbol}")
        price, seen, until = float(hours[-1][4]), [], time.monotonic() + TICK_SECONDS
        for hour in hours:
            while True:
                ticks = mt5.copy_ticks_from(symbol, int(hour[0]), 100, mt5.COPY_TICKS_INFO)
                gaps = [float(t[2] - t[1]) for t in (() if ticks is None else ticks)
                        if 0 < t[1] <= t[2] and t[0] < hour[0] + 3600]
                if gaps or time.monotonic() >= until:
                    break
                time.sleep(2)  # MetaTrader has to load them first
            seen += [statistics.mean(gaps)] if gaps else []
        if len(seen) < 8:  # no ticks to be had: the lowest spread of each minute comes nearest
            minutes = mt5.copy_rates_from_pos(symbol, TIMEFRAMES["1m"], 1, 5000)
            seen = [int(m[6]) * info.point for m in (() if minutes is None else minutes)]
        spread = statistics.median(seen) if seen else 0.0
        if not spread > 0:  # some brokers keep no record of it
            bid, ask = self.tick(symbol)
            spread = ask - bid
        night = self._night(symbol, info, price)
        return Costs(spread / price, info.swap_long * night, info.swap_short * night)

    def _night(self, symbol: str, info, price: float) -> float:
        """What 1 in the broker's figures for a night's financing is, as a share of the price."""
        mt5, mode = self.mt5, info.swap_mode
        if mode == mt5.SYMBOL_SWAP_MODE_DISABLED:
            return 0.0
        if mode in (mt5.SYMBOL_SWAP_MODE_POINTS, mt5.SYMBOL_SWAP_MODE_REOPEN_CURRENT, mt5.SYMBOL_SWAP_MODE_REOPEN_BID):
            return info.point / price
        if mode in (mt5.SYMBOL_SWAP_MODE_INTEREST_CURRENT, mt5.SYMBOL_SWAP_MODE_INTEREST_OPEN):
            return 1 / 36000  # percent a year, by the banks' year of 360 days
        # The rest is money for each lot: in the account's currency, or in one of the symbol's.
        if mode == mt5.SYMBOL_SWAP_MODE_CURRENCY_DEPOSIT:
            hundredth = mt5.order_calc_profit(mt5.ORDER_TYPE_BUY, symbol, 1.0, price, price * 1.01)
            if not hundredth:
                self._fail(f"Could not read the costs of {symbol}")
            return 0.01 / hundredth
        currency = {mt5.SYMBOL_SWAP_MODE_CURRENCY_SYMBOL: info.currency_base,
                    mt5.SYMBOL_SWAP_MODE_CURRENCY_MARGIN: info.currency_margin}.get(mode)
        units = info.trade_contract_size
        return 1 / (units if currency == info.currency_base != info.currency_profit else units * price)

    def tick(self, symbol: str) -> tuple[float, float]:
        tick = self.mt5.symbol_info_tick(symbol)
        if tick is None or not tick.bid > 0 or not tick.ask > 0:
            self._fail(f"No price for {symbol}")
        return tick.bid, tick.ask

    def positions(self) -> list[Position]:
        found = self.mt5.positions_get()
        if found is None:
            self._fail("Could not read the open positions")
        buy = self.mt5.POSITION_TYPE_BUY
        return [
            Position(p.ticket, p.symbol, 1 if p.type == buy else -1, p.volume, p.price_open,
                     p.sl, p.tp, p.magic, int(p.time), p.profit + p.swap)
            for p in found
        ]

    def _kind(self, side: int) -> int:
        return self.mt5.ORDER_TYPE_BUY if side > 0 else self.mt5.ORDER_TYPE_SELL

    def loss_per_lot(self, symbol: str, side: int, price: float, sl: float) -> float | None:
        """What one lot loses, in the account's currency, if the stop-loss is hit."""
        loss = self.mt5.order_calc_profit(self._kind(side), symbol, 1.0, price, sl)
        return None if loss is None else abs(loss)

    def margin(self, symbol: str, side: int, volume: float, price: float) -> float | None:
        return self.mt5.order_calc_margin(self._kind(side), symbol, volume, price)

    def _send(self, request: dict) -> Answer | None:
        request = {**request, "action": self.mt5.TRADE_ACTION_DEAL, "deviation": 30,
                   "type_time": self.mt5.ORDER_TIME_GTC}
        result = self.mt5.order_send(request)
        return None if result is None else Answer(result.retcode, result.comment, result.volume, result.order)

    def open(self, symbol: str, side: int, volume: float, price: float, sl: float, tp: float,
             magic: int, comment: str, filling: int) -> Answer | None:
        """A market order that carries its stop-loss and take-profit. None: no answer came."""
        return self._send({
            "symbol": symbol, "volume": volume, "type": self._kind(side), "price": price,
            "sl": sl, "tp": tp, "magic": magic, "comment": comment, "type_filling": filling,
        })

    def shut(self, pos: Position, price: float, filling: int) -> Answer | None:
        """Close a position with the opposite market order."""
        return self._send({
            "symbol": pos.symbol, "volume": pos.volume, "type": self._kind(-pos.side),
            "position": pos.ticket, "price": price, "magic": pos.magic, "type_filling": filling,
        })

    def move_stop(self, pos: Position, sl: float) -> Answer | None:
        """Give an open position another stop-loss. Its target stays."""
        result = self.mt5.order_send({
            "action": self.mt5.TRADE_ACTION_SLTP, "symbol": pos.symbol, "position": pos.ticket,
            "sl": sl, "tp": pos.tp, "magic": pos.magic,
        })
        return None if result is None else Answer(result.retcode, result.comment)

    def history(self, days: int) -> list[Closed]:
        """Positions that were opened and closed in the last `days` days, oldest first."""
        now = datetime.now(timezone.utc)  # the broker's clock may run hours ahead of it
        deals = self.mt5.history_deals_get(now - timedelta(days=days), now + timedelta(days=2))
        if deals is None:
            self._fail("Could not read the trade history")
        by_position: dict[int, list] = {}
        for d in deals:
            if d.position_id:
                by_position.setdefault(d.position_id, []).append(d)
        found = []
        for ticket, own in by_position.items():
            ins = [d for d in own if d.entry == self.mt5.DEAL_ENTRY_IN]
            outs = [d for d in own if d.entry != self.mt5.DEAL_ENTRY_IN]
            if not ins or sum(d.volume for d in outs) < sum(d.volume for d in ins) - 1e-9:
                continue  # still open, or opened before the time asked about
            found.append(Closed(
                ticket, ins[0].symbol, 1 if ins[0].type == self.mt5.DEAL_TYPE_BUY else -1, ins[0].magic,
                sum(d.profit + d.swap + d.commission + d.fee for d in own), int(max(d.time for d in outs)),
            ))
        return sorted(found, key=lambda c: c.time)

    def outcome(self, ticket: int) -> tuple[float, str] | None:
        """Profit of a closed position and how it ended, or None if not on record yet."""
        deals = self.mt5.history_deals_get(position=ticket)
        ends = [d for d in deals or () if d.entry != self.mt5.DEAL_ENTRY_IN]
        if not ends:
            return None
        profit = sum(d.profit + d.swap + d.commission + d.fee for d in deals)
        reasons = {self.mt5.DEAL_REASON_SL: "stop-loss", self.mt5.DEAL_REASON_TP: "target reached",
                   self.mt5.DEAL_REASON_SO: "closed by the broker, the margin ran out"}
        return profit, reasons.get(ends[-1].reason, "closed")
