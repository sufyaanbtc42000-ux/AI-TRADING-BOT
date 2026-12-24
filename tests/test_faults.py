"""Run the live order code against an exchange where everything goes wrong at random.

After every loop the bot's ledger must match the exchange, or the pair must be
frozen with an alert. Coins the user already owned must never be touched.
"""

import argparse
import dataclasses
import math
import random

import ccxt
import pytest

from bot import __main__ as cli
from bot import config, engine as engine_module, exchange as exchange_module
from bot.engine import Engine
from bot.exchange import LiveBroker, Market
from bot.strategy import Signal
from bot.telegram import Telegram

SYM = "BTC/USD"
OWN_COINS = 5.0
SEEDS = 40
STEP = 14_400_000


class Killed(BaseException):
    """The PC lost power."""


class SimExchange:
    """Spot exchange with real balances, resting stop orders and random faults."""

    id = "kraken"

    def __init__(self, rng, chaos):
        self.rng, self.chaos = rng, chaos
        self.last = 100.0
        self.usd, self.btc = 5_000.0, OWN_COINS
        self.orders = {}
        self.buys = 0
        self.markets = {SYM: {"spot": True, "active": True}}

    # Faults

    def _maybe(self, *errors):
        if self.rng.random() < self.chaos:
            raise self.rng.choice(errors)

    def _before(self):
        self._maybe(ccxt.NetworkError("offline"), ccxt.ExchangeNotAvailable("busy"),
                    ccxt.InvalidNonce("nonce"), ccxt.DDoSProtection("slow down"), Killed())
        if self.rng.random() < self.chaos:
            self.move(self.last * self.rng.uniform(0.93, 1.03))  # the market does not wait

    def _after(self):
        self._maybe(ccxt.RequestTimeout("reply lost"), ccxt.ExchangeError("EService:Timeout"), Killed())

    # Market

    def move(self, price):
        self.last = price
        for order in self.orders.values():
            if order["status"] == "open" and order["stop"] and price <= order["stop"]:
                self._execute(order, order["amount"])

    def _execute(self, order, qty):
        cost = qty * self.last
        if order["side"] == "buy":
            self.usd -= cost * 1.004
            self.btc += qty
        else:
            self.usd += cost * 0.996
            self.btc -= qty
        assert self.btc > OWN_COINS - 1e-9, "sold coins that belong to the user"
        done = qty >= order["amount"]
        order.update(status="closed" if done else "canceled", filled=qty, average=self.last,
                     cost=cost, fee={"cost": cost * 0.004, "currency": "USD"})

    # ccxt interface

    def load_markets(self, reload=False):
        if reload:
            self._before()
        return self.markets

    def market(self, _symbol):
        return {"limits": {"amount": {"min": 0.0001}, "cost": {"min": 1}}}

    def amount_to_precision(self, _symbol, qty):
        return str(math.floor(qty * 1e6) / 1e6)

    def fetch_ticker(self, _symbol):
        self._before()
        return {"last": self.last}

    def fetch_balance(self):
        self._before()
        return {"USD": {"free": self.usd}}

    def create_order(self, _symbol, _type, side, qty, _price=None, params=None):
        self._before()
        self._maybe(ccxt.InvalidOrder("refused"), ccxt.InsufficientFunds("refused"),
                    ccxt.ExchangeError("EOrder:Orders limit exceeded"))
        stop = (params or {}).get("stopLossPrice")
        held = sum(o["amount"] for o in self.orders.values() if o["status"] == "open" and o["stop"])
        if side == "sell" and qty > self.btc - held + 1e-9:
            raise ccxt.InsufficientFunds("not enough coins")
        oid = f"O{len(self.orders) + 1}"
        order = {"id": oid, "side": side, "amount": qty, "stop": stop, "status": "open", "filled": 0,
                 "slow": self.rng.randrange(3) if self.rng.random() < self.chaos else 0}
        self.orders[oid] = order
        if stop is None:
            self.buys += side == "buy"
            partial = self.rng.random() < self.chaos / 3
            self._execute(order, qty * self.rng.uniform(0.2, 0.9) if partial else qty)
        elif self.last <= stop:
            self._execute(order, qty)
        self._after()
        return {"id": oid}

    def cancel_order(self, oid, _symbol):
        self._before()
        if self.orders[oid]["status"] != "open":
            raise ccxt.OrderNotFound("not open")
        self.orders[oid]["status"] = "canceled"
        self._after()

    def fetch_order(self, oid, _symbol):
        self._before()
        order = self.orders[oid]
        if order["slow"] and order["stop"] is None:  # the status lags behind
            order["slow"] -= 1
            return {"id": oid, "side": order["side"], "status": "open", "filled": 0}
        return {k: v for k, v in order.items() if k not in ("stop", "slow")}

    # Truth, for the checks

    @property
    def bot_coins(self):
        return self.btc - OWN_COINS

    @property
    def open_stops(self):
        return [o for o in self.orders.values() if o["status"] == "open"]


@pytest.fixture
def cfg(defaults, monkeypatch):
    monkeypatch.setattr(exchange_module.time, "sleep", lambda _s: None)
    return dataclasses.replace(defaults, mode="live", symbols=[SYM])


def follow_instructions(sim, store, cfg, capsys):
    """Do what the alert and the resolve command tell the user to do."""

    def resolve(**answer):
        options = {"symbol": SYM, "sold_at": None, "still_held": False, "not_held": False, **answer}
        cli.cmd_resolve(cfg, argparse.Namespace(**options))
        return capsys.readouterr().out

    text = resolve()
    for order in sim.open_stops:
        order["status"] = "canceled"
    if store.positions():
        assert "--sold-at" in text and "--still-held" in text
        if sim.bot_coins > store.positions()[SYM].qty * 0.99:
            resolve(still_held=True)
            return
        price = sim.last
        sim.btc = OWN_COINS  # sells what a partial fill left over
        resolve(sold_at=price)
    else:
        assert "--not-held" in text
        sim.btc = OWN_COINS
        resolve(not_held=True)


@pytest.mark.parametrize("chaos", [0.0, 0.02, 0.08, 0.2])
def test_ledger_and_exchange_agree_whatever_goes_wrong(chaos, cfg, monkeypatch, capsys, tmp_path):
    signal, clock = [None], [0]
    monkeypatch.setattr(engine_module, "signals", lambda _c, _s: signal)
    monkeypatch.setattr(Engine, "_now_ms", staticmethod(lambda: clock[0]))
    seen = dict(trades=0, frozen=0, killed=0, stops=0)

    for seed in range(SEEDS):
        rng = random.Random(seed)
        sim = SimExchange(rng, chaos)
        monkeypatch.setattr(config, "ROOT", tmp_path / str(seed))  # new records each time
        clock[0], signal[0] = 10_000 * STEP, Signal(False, False, 2.0)
        messages, entries, clean = [], 0, True

        def boot():
            telegram = Telegram()
            telegram.send = messages.append
            store = cli.open_store(cfg)
            store.db.execute("PRAGMA synchronous = OFF")  # only makes the test faster
            market = Market(sim, cfg)
            market.candles = lambda _s, n, _now=None: [[clock[0] - STEP]] * n
            return Engine(cfg, store, market, LiveBroker(sim, cfg, store), telegram), store

        engine, store = boot()
        for _ in range(60):
            if rng.random() < 0.4:  # a new candle
                clock[0] += STEP
                signal[0] = Signal(rng.random() < 0.5, rng.random() < 0.3, 2.0)
                entries += signal[0].enter
            sim.move(sim.last * math.exp(rng.gauss(0, 0.012)))
            try:
                engine.tick()
            except Killed:
                seen["killed"] += 1
                store.db.close()
                engine, store = boot()

            # Now two loops in which nothing new goes wrong. (Two, because a stop can
            # fill the moment it is placed, which the bot notices one loop later.)
            sim.chaos = 0
            engine.tick()
            engine.tick()

            assert sim.buys <= entries, "bought twice on one signal"
            if store.pending():
                seen["frozen"] += 1
                assert any("ACTION NEEDED" in m for m in messages), "frozen without telling the user"
                before = len(sim.orders)
                engine.tick()
                assert len(sim.orders) == before, "sent an order for a frozen pair"
                follow_instructions(sim, store, cfg, capsys)
                messages.clear()
                clean = False
                engine.tick()
                engine.tick()

            pos = store.positions().get(SYM)
            assert not store.pending()
            if pos:
                assert pos.qty == pytest.approx(sim.bot_coins, abs=1e-4)
                assert [o["id"] for o in sim.open_stops] == [pos.stop_id], "no stop, or a stray one"
                assert sim.open_stops[0]["amount"] == pytest.approx(pos.qty, abs=1e-5)
            else:
                assert sim.bot_coins == pytest.approx(0, abs=1e-3)
                assert not sim.open_stops, "a stop order was left behind"
            if clean:
                assert store.number("cash") - 1000 == pytest.approx(sim.usd - 5000, abs=0.5)
            sim.chaos = chaos
        seen["trades"] += store.trade_stats()[0]
        seen["stops"] += sum(1 for m in messages if "stop-loss hit" in m)
        store.db.close()

    assert seen["trades"] > 150
    if chaos == 0:
        assert seen["frozen"] == seen["killed"] == 0 and seen["stops"] > 10
    else:
        assert seen["frozen"] > 10 and seen["killed"] > 10
