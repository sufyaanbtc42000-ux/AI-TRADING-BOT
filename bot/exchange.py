"""Market data and order execution (simulated or real)."""

import logging
import os
import sqlite3
import time

import ccxt

from .config import Config, ConfigError
from .store import Fill, Position, Store

log = logging.getLogger(__name__)

# The exchange answered that it did not take the order.
REFUSED = (
    ccxt.ArgumentsRequired,
    ccxt.AuthenticationError,
    ccxt.BadRequest,
    ccxt.InsufficientFunds,
    ccxt.InvalidOrder,
    ccxt.NotSupported,
    ccxt.OperationRejected,
)
# It did not take the order this time, but the same order may work later.
BUSY = (ccxt.DDoSProtection, ccxt.InvalidNonce, ccxt.OnMaintenance, ccxt.RateLimitExceeded)

# Always charge fees in the quote currency, so the coins bought are the coins held.
ORDER_PARAMS = {"kraken": {"oflags": "fciq"}}

# A PC clock that differs more than this from the exchange's counts as wrong.
CLOCK_TOLERANCE_MS = 30_000

# A fee above this share of the trade means it was reported in some other unit.
MAX_FEE = 0.05

# How far to jump ahead when an exchange has no candles for a stretch of time.
# Smaller than the smallest window any exchange returns, so that none are missed.
GAP_CANDLES = 100


class Rejected(Exception):
    """The exchange definitely did not execute the order."""


class Unknown(Exception):
    """An order may or may not have executed. A human has to look."""


class StopMissing(Exception):
    """The stop-loss order is no longer on the exchange."""


def connect(cfg: Config, name: str | None = None) -> ccxt.Exchange:
    options = {"enableRateLimit": True, "timeout": 20000}
    if cfg.live and name is None:
        options |= {
            "apiKey": os.environ["EXCHANGE_API_KEY"].strip(),
            "secret": os.environ["EXCHANGE_API_SECRET"].strip(),
        }
    name = name or cfg.exchange
    if name == "binance":
        options["options"] = {
            # Binance refuses orders if the PC clock is a second ahead of its own.
            "adjustForTimeDifference": True,
            # Spot only, and nothing that needs the API key just to start up.
            "fetchCurrencies": False,
            "fetchMargins": False,
            "fetchMarkets": {"types": ["spot"]},
        }
    if name not in ccxt.exchanges:
        raise ConfigError(f'"{name}" is not an exchange name. Use small letters, such as "kraken".')
    client = getattr(ccxt, name)(options)
    pace = client.throttle

    def throttle(cost=None) -> None:
        # ccxt spaces its requests by the PC clock. After that clock is set back, it
        # would wait until the old time comes round again, which can be hours.
        client.lastRestRequestTimestamp = min(client.lastRestRequestTimestamp, client.milliseconds())
        pace(cost)

    client.throttle = throttle
    if name == "kraken":
        client.nonce = KrakenNonce(client)
    return client


class KrakenNonce:
    """Kraken takes a request only if its number, the nonce, is higher than the last one
    it had from the API key. ccxt takes the number from this PC's clock. So a clock that
    was ahead and is put right locked the key out for as long as it had been ahead, and
    a clock that is behind locked it out at once. Two things prevent that here."""

    def __init__(self, client: ccxt.Exchange):
        self.client = client
        self.ahead: float | None = None  # the exchange's time minus time.monotonic(), in ms
        self.store: Store | None = None

    def follow(self, exchange_ms: float | None) -> None:
        """Count by the exchange's clock from now on (None: by this PC's again)."""
        # Kept as a distance from the steady clock, which does not jump at the moment
        # Windows puts the PC's clock right.
        self.ahead = None if exchange_ms is None else exchange_ms - time.monotonic() * 1000

    def __call__(self) -> int:
        # 1. While this PC's clock is wrong, the number follows the exchange's clock.
        number = self.client.milliseconds()
        if self.ahead is not None:
            number = int(time.monotonic() * 1000 + self.ahead)
        # 2. The ledger keeps the highest one used, so the next is higher whatever the
        # clocks say, also in another window and after a restart.
        if self.store:
            try:
                if not self.store.get("nonce"):
                    # The first one in this ledger: the key may last have been used by
                    # this PC's clock, as older versions did, so start above both clocks.
                    number = max(number, self.client.milliseconds())
                number = self.store.next_nonce(number)
            except sqlite3.Error as e:  # the order must still go out
                log.warning("Could not save the request number: %s", e)
        return number


def remember_nonces(client: ccxt.Exchange, store: Store) -> None:
    """Keep Kraken's request numbers in this ledger. Other exchanges do not need it."""
    nonce = getattr(client, "nonce", None)
    if isinstance(nonce, KrakenNonce):
        nonce.store = store


def _refused(error: Exception) -> bool:
    """Whether this error proves that the order was not executed."""
    if isinstance(error, REFUSED):
        return True
    # ccxt has no class for many of Kraken's errors. Those about the order or the
    # API key are refusals. Its other unlisted errors, such as service timeouts,
    # do not say what happened to the order.
    text = str(error)
    return isinstance(error, ccxt.ExchangeError) and ("EOrder:" in text or "EAPI:" in text)


def _busy(error: Exception) -> bool:
    """Whether the order was not taken for now, and the same order may work later."""
    # "EService:Market in limit_only mode" and the like have no class in ccxt either.
    return isinstance(error, BUSY) or (
        type(error) is ccxt.ExchangeError and "EService:Market in" in str(error)
    )


def free_balance(client: ccxt.Exchange, quote: str) -> float:
    """Money the account can spend, including Kraken's Auto Earn balance (".F")."""
    balance = client.fetch_balance()
    return sum(float((balance.get(code) or {}).get("free") or 0) for code in (quote, f"{quote}.F"))


def _fees(order: dict) -> list[dict]:
    fees = order.get("fees") or [order.get("fee") or {}]
    return [f for f in fees if f.get("cost") is not None and f.get("currency")]


class Market:
    """Public market data."""

    def __init__(self, client: ccxt.Exchange, cfg: Config):
        self.client = client
        self.cfg = cfg

    def check_symbols(self) -> None:
        self.client.load_markets()
        for symbol in self.cfg.symbols:
            market = self.client.markets.get(symbol)
            if not market or not market.get("spot"):
                raise ConfigError(f"{symbol} is not a spot pair on {self.client.id}")
            if market.get("active") is False:
                log.warning("%s is not trading on %s right now", symbol, self.client.id)
            # Binance allows stop-loss market orders only on some pairs.
            kinds = (market.get("info") or {}).get("orderTypes")
            if self.cfg.live and self.client.id == "binance" and "STOP_LOSS" not in (kinds or []):
                raise ConfigError(
                    f"Binance does not allow stop-loss market orders for {symbol}, "
                    "so the bot could not protect it. Choose another pair."
                )

    def refresh(self) -> None:
        """Reload the order rules, such as how many decimals a price may have. Exchanges
        change them now and then, and refuse orders that follow the old ones."""
        self.client.load_markets(True)

    def clock_error(self) -> int | None:
        """How many ms this PC's clock is behind the exchange's. Negative if it is ahead.
        None if the exchange does not tell its time."""
        if not getattr(self.client, "has", {}).get("fetchTime"):
            return None
        asked = time.time()
        server = self.client.fetch_time()
        error = int(server - (asked + time.time()) / 2 * 1000)
        nonce = getattr(self.client, "nonce", None)
        if isinstance(nonce, KrakenNonce):
            nonce.follow(server if abs(error) > CLOCK_TOLERANCE_MS else None)
        return error

    def price(self, symbol: str) -> float:
        price = self.client.fetch_ticker(symbol).get("last")
        if not price or price <= 0:
            raise ccxt.BadResponse(f"no price for {symbol}")
        return float(price)

    def candles(self, symbol: str, count: int, now_ms: int | None = None) -> list[list[float]]:
        """The last `count` closed candles, oldest first."""
        step = self.cfg.timeframe_ms
        now_ms = now_ms or int(time.time() * 1000)
        since = (now_ms // step - count) * step
        found: dict[int, list[float]] = {}
        while since + step <= now_ms:
            batch = self.client.fetch_ohlcv(symbol, self.cfg.timeframe, since=since, limit=1000)
            fresh = [c for c in batch if c[0] >= since]
            if fresh:
                found.update((c[0], c) for c in fresh)
                since = max(c[0] for c in fresh) + step
            else:  # before the coin was listed, or an outage: look further on
                since += GAP_CANDLES * step
        closed = [found[t] for t in sorted(found) if t + step <= now_ms]
        return closed[-count:]

    def round_qty(self, symbol: str, qty: float, price: float) -> float:
        """Round down to the exchange's step; 0 if too small to be sold again at `price`."""
        self.client.load_markets()

        def floor(amount: float) -> float:
            try:
                return float(self.client.amount_to_precision(symbol, amount))
            except ccxt.InvalidOrder:  # rounds to zero
                return 0.0

        qty = floor(qty)
        # Where the fee is taken in coins, a little less than this is left to sell.
        left = floor(qty * (1 - self.cfg.costs.fee))
        limits = self.client.market(symbol)["limits"]
        min_qty = (limits.get("amount") or {}).get("min") or 0
        min_cost = (limits.get("cost") or {}).get("min") or 0
        # The 1.2 leaves room for a sale somewhat below `price`.
        if left <= 0 or left < min_qty or left * price < min_cost * 1.2:
            return 0.0
        return qty


class PaperBroker:
    """Fills orders instantly at the current price plus slippage and fees."""

    def __init__(self, cfg: Config):
        self.costs = cfg.costs

    def buy(self, symbol: str, qty: float, price: float) -> Fill:
        gross = qty * price * (1 + self.costs.slippage)
        return Fill(qty, gross, gross * self.costs.fee)

    def sell(self, pos: Position, price: float) -> Fill:
        gross = pos.qty * price * (1 - self.costs.slippage)
        return Fill(pos.qty, gross, gross * self.costs.fee)

    def place_stop(self, pos: Position) -> str:
        return "paper"

    def check_stop(self, pos: Position, price: float) -> Fill | None:
        return self.sell(pos, price) if price <= pos.stop else None


class LiveBroker:
    """Real spot orders. The stop-loss rests on the exchange, so it still works
    if this PC, its power or its internet goes down.

    Every order is written to the ledger as pending before it is sent. If the
    reply never arrives the pending row stays, and that symbol is frozen rather
    than risking the same order twice.
    """

    def __init__(self, client: ccxt.Exchange, cfg: Config, store: Store):
        self.client = client
        self.cfg = cfg
        self.store = store
        remember_nonces(client, store)

    def _submit(self, symbol: str, side: str, qty: float, price: float | None, params: dict) -> str:
        kind = "stop-loss" if params else f"market {side}"
        params = {**ORDER_PARAMS.get(self.client.id, {}), **params}
        self.store.set_pending(symbol, f"{kind} {qty:.8g}")
        try:
            order = self.client.create_order(symbol, "market", side, qty, price, params)
        except Exception as e:
            if _busy(e):
                self.store.clear_pending(symbol)
                # Always as a "try again later" error, which the loop knows how to handle.
                raise e if isinstance(e, BUSY) else ccxt.OnMaintenance(str(e)) from e
            if not _refused(e):
                raise Unknown(f"{kind} sent but got no clear answer: {e}") from e
            self.store.clear_pending(symbol)
            raise Rejected(f"{kind} rejected: {e}") from e
        if not order.get("id"):
            raise Unknown(f"{kind} sent but no order id came back")
        self.store.set_pending(symbol, f"{kind} {qty:.8g}, order {order['id']}")
        self._last = order
        return order["id"]

    def _fill(self, order: dict, symbol: str) -> Fill:
        filled = float(order.get("filled") or 0)
        gross = float(order.get("cost") or 0) or filled * float(order.get("average") or 0)
        if filled <= 0 or gross <= 0:
            note = f"order {order.get('id')} is done but shows no fill details"
            self.store.set_pending(symbol, note)
            raise Unknown(note)
        base, quote = symbol.split("/")
        fees = _fees(order)
        qty, fee = filled, 0.0
        for f in fees:
            if f["currency"] == base:
                # Taken out of the coins traded. On a buy we simply hold fewer.
                if order.get("side") == "buy":
                    qty -= float(f["cost"])
                else:
                    fee += float(f["cost"]) * gross / filled
            elif f["currency"] == quote:
                fee += float(f["cost"])
            else:  # e.g. BNB: estimate
                fee += gross * self.cfg.costs.fee
        if not fees or fee > gross * MAX_FEE or qty < filled * (1 - MAX_FEE):
            if fees:
                log.error("Ignoring an impossible fee on order %s: %s", order.get("id"), fees)
            qty, fee = filled, gross * self.cfg.costs.fee
        return Fill(qty, gross, fee)

    def _await_fill(self, order_id: str, symbol: str, qty: float, side: str) -> Fill:
        created = self._last
        order = created
        for attempt in range(10):
            try:
                order = self.client.fetch_order(order_id, symbol)
            except Exception as e:
                log.warning("Could not read order %s yet: %s", order_id, e)
            if order.get("status") in ("closed", "canceled", "expired", "rejected"):
                break
            time.sleep(min(1 + attempt, 5))
        else:
            raise Unknown(f"order {order_id} is still not finished")

        filled = float(order.get("filled") or 0)
        if filled == 0 and order["status"] != "closed":
            self.store.clear_pending(symbol)
            raise Rejected(f"order {order_id} ended as {order['status']} with nothing filled")
        if side == "sell" and filled < qty * 0.999:
            raise Unknown(f"sell {order_id} only filled {filled:.8g} of {qty:.8g}")
        # Some exchanges report fees only in the reply to the order itself.
        return self._fill({**order, "side": side, "fees": _fees(order) or _fees(created)}, symbol)

    def free(self) -> float:
        """Money in the account that is not tied up in orders."""
        return free_balance(self.client, self.cfg.quote)

    def buy(self, symbol: str, qty: float, price: float) -> Fill:
        free = self.free()
        needed = qty * price * (1 + self.cfg.costs.fee)
        if free < needed:
            raise Rejected(f"needs {needed:.2f} {self.cfg.quote}, account has {free:.2f} free")
        order_id = self._submit(symbol, "buy", qty, None, {})
        return self._await_fill(order_id, symbol, qty, "buy")

    def _sellable(self, pos: Position) -> float:
        # Rounded down; the dust left over is too small to trade.
        return float(self.client.amount_to_precision(pos.symbol, pos.qty))

    def sell(self, pos: Position, price: float) -> Fill:
        """Cancel the stop, then sell. If the stop filled first, use that fill."""
        self.client.load_markets()
        if pos.stop_id:
            try:
                self.client.cancel_order(pos.stop_id, pos.symbol)
            except ccxt.AuthenticationError:
                raise  # the API key may not cancel orders: the user has to hear that
            except ccxt.ExchangeError as e:  # already filled or cancelled
                log.info("Cancelling stop %s: %s", pos.stop_id, e)
            for _ in range(5):
                try:
                    filled = self.check_stop(pos, price)
                except StopMissing:
                    self.store.set_stop(pos.symbol, None)
                    break
                if filled:
                    return filled
                time.sleep(1)
            else:
                raise RuntimeError(f"stop for {pos.symbol} not cancelled yet, will retry")
        qty = self._sellable(pos)
        order_id = self._submit(pos.symbol, "sell", qty, None, {})
        return self._await_fill(order_id, pos.symbol, qty, "sell")

    def place_stop(self, pos: Position) -> str:
        self.client.load_markets()
        return self._submit(
            pos.symbol, "sell", self._sellable(pos), None, {"stopLossPrice": pos.stop}
        )

    def check_stop(self, pos: Position, price: float) -> Fill | None:
        order = self.client.fetch_order(pos.stop_id, pos.symbol)
        status = order.get("status")
        if status == "closed":
            return self._fill({**order, "side": "sell"}, pos.symbol)
        if status in ("canceled", "expired", "rejected"):
            if float(order.get("filled") or 0) > 0:
                note = f"stop {pos.stop_id} was cancelled after a partial fill"
                self.store.set_pending(pos.symbol, note)
                raise Unknown(note)
            raise StopMissing(pos.symbol)
        return None
