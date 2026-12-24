"""The link to the MetaTrader 5 program on this PC. Everything the bot asks of it goes
through this file, so that the rest can be tested without MetaTrader."""

from dataclasses import dataclass

TIMEFRAMES = {"15m": 15, "1h": 16385, "4h": 16388}  # MetaTrader's own numbers for them
DONE = (10008, 10009, 10010)  # placed, done, done in part
UNCLEAR = (10012, 10031)  # timed out, no connection: the order may or may not have gone through
MARKET_CLOSED = 10018
BAD_FILLING = 10030
FILLINGS = (0, 1, 2)  # fill or kill, immediate or cancel, return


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


@dataclass(frozen=True)
class Answer:
    code: int
    comment: str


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
            connected=bool(t.connected),
        )

    def symbols(self) -> list[Symbol]:
        found = self.mt5.symbols_get()
        if found is None:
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
                     p.sl, p.tp, p.magic, int(p.time))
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
        return None if result is None else Answer(result.retcode, result.comment)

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

    def outcome(self, ticket: int) -> tuple[float, str] | None:
        """Profit of a closed position and how it ended, or None if not on record yet."""
        deals = self.mt5.history_deals_get(position=ticket)
        ends = [d for d in deals or () if d.entry != self.mt5.DEAL_ENTRY_IN]
        if not ends:
            return None
        profit = sum(d.profit + d.swap + d.commission + d.fee for d in deals)
        reasons = {self.mt5.DEAL_REASON_SL: "stop-loss", self.mt5.DEAL_REASON_TP: "target reached"}
        return profit, reasons.get(ends[-1].reason, "closed")
