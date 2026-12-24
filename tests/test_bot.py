import dataclasses
import math
import random
import sqlite3

import ccxt
import pytest
import requests

from bot import backtest, config, engine as engine_module, exchange as exchange_module
from bot.engine import Engine
from bot.exchange import LiveBroker, Market, PaperBroker, Rejected, Unknown
from bot.store import Fill, Store
from bot.strategy import Signal, position_size, signals
from bot.telegram import Telegram

STEP = 14_400_000
SYM = "BTC/USD"


@pytest.fixture
def cfg():
    base = config.load(config.ROOT / "config.toml")
    return dataclasses.replace(base, mode="paper", exchange="kraken", symbols=[SYM], timeframe="4h",
                               capital=1000.0)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(exchange_module.time, "sleep", lambda _s: None)


def walk(n, seed=1, drift=0.0):
    rng, price, out = random.Random(seed), 100.0, []
    for i in range(n):
        open_ = price
        price *= math.exp(rng.gauss(drift, 0.015))
        high, low = max(open_, price) * 1.004, min(open_, price) * 0.996
        out.append([i * STEP, open_, high, low, price, 1.0])
    return out


class FakeClient:
    """An in-memory spot exchange that behaves like ccxt."""

    id = "fake"

    def __init__(self, price=100.0):
        self.last = price
        self.orders = {}
        self.sent = []
        self.fail_create = None  # callable(type, params) -> exception or None
        self.balance = 10_000.0
        self.markets = {SYM: {"spot": True, "active": True}}

    def load_markets(self):
        return self.markets

    def market(self, _symbol):
        return {"limits": {"amount": {"min": 0.0001}, "cost": {"min": 1}}}

    def amount_to_precision(self, _symbol, qty):
        return str(math.floor(qty * 1e6) / 1e6)

    def fetch_balance(self):
        return {"USD": {"free": self.balance}}

    def fetch_ticker(self, _symbol):
        if isinstance(self.last, Exception):
            raise self.last
        return {"last": self.last}

    def create_order(self, symbol, type_, side, qty, price=None, params=None):
        params = params or {}
        self.sent.append((side, qty, params))
        error = self.fail_create and self.fail_create(side, params)
        if error:
            raise error
        oid = f"O{len(self.orders) + 1}"
        self.orders[oid] = {"id": oid, "side": side, "amount": qty, "status": "open", "filled": 0}
        if not params:
            self.fill(oid, self.last)
        return {"id": oid}

    def fill(self, oid, price):
        order = self.orders[oid]
        cost = order["amount"] * price
        order.update(status="closed", filled=order["amount"], average=price, cost=cost,
                     fee={"cost": cost * 0.004, "currency": "USD"})

    def cancel_order(self, oid, _symbol):
        if self.orders[oid]["status"] != "open":
            raise ccxt.OrderNotFound("gone")
        self.orders[oid]["status"] = "canceled"

    def fetch_order(self, oid, _symbol):
        return dict(self.orders[oid])


class Rig:
    def __init__(self, cfg, live, monkeypatch):
        self.cfg = dataclasses.replace(cfg, mode="live" if live else "paper")
        self.client = FakeClient()
        self.store = Store(":memory:", cfg.capital)
        self.telegram = Telegram()
        self.messages = []
        self.telegram.send = self.messages.append
        self.market = Market(self.client, self.cfg)
        broker = LiveBroker(self.client, self.cfg, self.store) if live else PaperBroker(self.cfg)
        self.engine = Engine(self.cfg, self.store, self.market, broker, self.telegram)
        self.now = 10_000 * STEP
        self.signal = Signal(False, False, 2.0)
        self.engine._now_ms = lambda: self.now
        self.market.candles = lambda _s, n: [[self.now - STEP - self.now % STEP]] * n
        monkeypatch.setattr(engine_module, "signals", lambda _c, _s: [self.signal])

    def tick(self, enter=False, exit=False, price=None):
        """Advance one candle and run the loop once."""
        self.now += STEP
        self.signal = Signal(enter, exit, 2.0)
        if price:
            self.client.last = price
        self.engine.tick()

    @property
    def pos(self):
        return self.store.positions().get(SYM)


@pytest.fixture(params=["paper", "live"])
def rig(request, cfg, monkeypatch):
    return Rig(cfg, request.param == "live", monkeypatch)


@pytest.fixture
def live(cfg, monkeypatch):
    return Rig(cfg, True, monkeypatch)


# Strategy ---------------------------------------------------------------


def test_signals_do_not_look_ahead(cfg):
    candles = walk(1200)
    full = signals(candles, cfg.strategy)
    assert any(s.enter for s in full) and any(s.exit for s in full)
    for n in (650, 800, 1100):
        assert signals(candles[:n], cfg.strategy) == full[:n]


def test_live_window_agrees_with_full_history(cfg):
    """The bot sees only the latest `warmup` candles; the backtest sees them all."""
    candles, n = walk(3000, seed=3), cfg.strategy.warmup
    full = signals(candles, cfg.strategy)
    same = [
        signals(candles[i - n + 1 : i + 1], cfg.strategy)[-1].exit == full[i].exit
        and signals(candles[i - n + 1 : i + 1], cfg.strategy)[-1].enter == full[i].enter
        for i in range(n, 3000, 7)
    ]
    assert sum(same) / len(same) > 0.99


def test_position_size_respects_every_cap(cfg):
    risk = cfg.risk
    assert position_size(1000, 1000, 100, 90, 0, risk) == pytest.approx(1.0)  # 1% risk
    assert position_size(1000, 1000, 100, 99, 0, risk) == pytest.approx(2.5)  # 25% cap
    assert position_size(1000, 50, 100, 99, 0, risk) == pytest.approx(0.495)  # cash
    assert position_size(1000, 1000, 100, 100, 0, risk) == 0
    assert position_size(1000, 1000, 100, -5, 0, risk) == 0


# Trading, paper and live ------------------------------------------------


def test_buy_then_exit_on_signal(rig):
    rig.tick(enter=True)
    assert rig.pos.stop == pytest.approx(95)
    assert rig.pos.stop_id
    rig.tick(exit=True, price=120)
    assert rig.pos is None
    count, wins, pnl = rig.store.trade_stats()
    assert (count, wins) == (1, 1)
    assert rig.store.number("cash") == pytest.approx(1000 + pnl)
    assert any(m.startswith("BUY") for m in rig.messages)
    assert any(m.startswith("SELL") and "Profit" in m for m in rig.messages)
    assert not rig.store.pending()


def test_one_decision_per_candle(rig):
    rig.tick(enter=True)
    rig.store.close_position(rig.pos, Fill(1, 100, 0), "test")
    rig.engine.tick()
    assert rig.pos is None


def test_daily_loss_limit_blocks_until_next_day(rig):
    rig.engine.tick()
    rig.store.set(cash="960.0")
    rig.tick(enter=True)
    assert rig.pos is None and "daily loss" in rig.messages[-1]
    rig.now += 86_400_000
    rig.tick(enter=True)
    assert rig.pos


def test_drawdown_halts_until_resumed(rig):
    rig.engine.tick()
    rig.store.set(cash="840.0")
    rig.now += 86_400_000
    rig.tick(enter=True)
    assert rig.pos is None and any(m.startswith("HALTED") for m in rig.messages)
    rig.store.set(halted="", peak="0.0")
    rig.tick(enter=True)
    assert rig.pos and not rig.store.get("halted")


def test_no_trading_on_a_stale_price(rig):
    rig.tick(enter=True)
    rig.client.last = ccxt.NetworkError("offline")
    rig.tick(exit=True)
    assert rig.pos  # nothing done
    rig.client.last = 101.0
    rig.engine.tick()
    assert rig.pos is None  # the exit was not lost


def test_paper_stop(cfg, monkeypatch):
    rig = Rig(cfg, False, monkeypatch)
    rig.tick(enter=True)
    rig.tick(price=94)
    assert rig.pos is None and "stop-loss hit" in rig.messages[-1]


# Live order safety ------------------------------------------------------


def test_exchange_stop_fill_is_recorded(live):
    live.tick(enter=True)
    live.client.fill(live.pos.stop_id, 94.8)
    live.client.last = 94.0
    sent = len(live.client.sent)
    live.engine.tick()
    assert live.pos is None and len(live.client.sent) == sent


def test_exit_does_not_sell_twice_if_stop_filled_first(live):
    live.tick(enter=True)
    live.client.fill(live.pos.stop_id, 95)
    fill = live.engine.broker.sell(live.pos, 95)
    assert fill.price == pytest.approx(95)
    assert [s for s in live.client.sent if s[0] == "sell" and not s[2]] == []


@pytest.mark.parametrize("which", ["buy", "stop", "sell"])
def test_lost_reply_freezes_symbol_and_never_resends(live, which):
    def fail(side, params):
        kind = "stop" if params else side
        return ccxt.RequestTimeout("timeout") if kind == which else None

    live.client.fail_create = fail
    live.tick(enter=True)
    if which == "sell":
        live.tick(exit=True)
    assert SYM in live.store.pending()
    assert any("ACTION NEEDED" in m for m in live.messages)
    live.client.fail_create = None
    sent = len(live.client.sent)
    live.tick(enter=True)
    live.tick(exit=True)
    assert len(live.client.sent) == sent


def test_rejected_stop_sells_at_once(live):
    live.client.fail_create = lambda _side, params: ccxt.InvalidOrder("no") if params else None
    live.tick(enter=True)
    assert live.pos is None
    assert live.store.trade_stats()[0] == 1


def test_rejected_buy_leaves_nothing_behind(live):
    live.client.fail_create = lambda side, _p: ccxt.InsufficientFunds("no")
    live.tick(enter=True)
    assert live.pos is None and not live.store.pending()
    assert live.store.number("cash") == 1000


def test_cancelled_stop_is_replaced(live):
    live.tick(enter=True)
    old = live.pos.stop_id
    live.client.orders[old]["status"] = "canceled"
    live.engine.tick()
    assert live.pos.stop_id != old
    assert live.client.orders[live.pos.stop_id]["status"] == "open"


def test_base_currency_fee_reduces_holding(live):
    order = {"side": "buy", "filled": 1.0, "cost": 100.0, "fees": [{"cost": 0.001, "currency": "BTC"}]}
    assert live.engine.broker._fill(order, SYM) == Fill(0.999, 100.0, 0.0)


def test_partial_sell_freezes(live):
    live.tick(enter=True)
    real = live.client.fill

    def half(oid, price):
        real(oid, price)
        live.client.orders[oid]["filled"] /= 2

    live.client.fill = half
    live.tick(exit=True)
    assert live.pos and SYM in live.store.pending()


# Real ccxt request building, without a network --------------------------


def offline(name, cfg, symbol, info):
    client = getattr(ccxt, name)({"apiKey": "k", "secret": "c2VjcmV0"})
    base, quote = symbol.split("/")
    client.set_markets([{
        "id": base + quote, "symbol": symbol, "base": base, "quote": quote, "baseId": base,
        "quoteId": quote, "type": "spot", "spot": True, "active": True, "contract": False,
        "swap": False, "future": False, "option": False, "margin": False, "info": info,
        "precision": {"amount": 0.00001, "price": 0.1},
        "limits": {"amount": {"min": 0.0001}, "cost": {"min": 5}},
    }])
    return client


@pytest.mark.parametrize("name,symbol", [("kraken", "BTC/USD"), ("binance", "BTC/USDT")])
def test_ccxt_builds_the_right_orders(name, symbol, cfg, monkeypatch):
    cfg = dataclasses.replace(cfg, symbols=[symbol])
    client = offline(name, cfg, symbol, {"orderTypes": ["MARKET", "STOP_LOSS"]})
    sent = []

    def capture(url, method="GET", headers=None, body=None):
        sent.append(f"{url}?{body}")
        raise ccxt.RequestTimeout("captured")

    monkeypatch.setattr(client, "fetch", capture)
    store = Store(":memory:", 1000)
    broker = LiveBroker(client, cfg, store)
    pos = store.open_position(symbol, Fill(0.0123456, 1234.0, 1.0), 95000.123)
    with pytest.raises(Unknown):
        broker.place_stop(pos)
    text = sent[-1].lower()
    assert "sell" in text and "0.01234" in text and "95000.1" in text
    assert "ordertype=stop-loss&" in text + "&" if name == "kraken" else "type=stop_loss&" in text
    with pytest.raises(Unknown):
        broker.sell(pos, 1.0)
    assert "=market" in sent[-1].lower() and "95000" not in sent[-1]


# Storage, config, Telegram, market data ---------------------------------


def test_ledger_survives_restart(tmp_path):
    path = tmp_path / "x.db"
    first = Store(path, 1000)
    first.open_position(SYM, Fill(1, 100, 1), 90)
    first.set_pending(SYM, "note")
    again = Store(path, 5000)
    assert again.number("cash") == 899
    assert again.positions()[SYM].cost == 101
    assert again.pending() == {SYM: "note"}


def test_failed_close_changes_nothing():
    store = Store(":memory:", 1000)
    pos = store.open_position(SYM, Fill(1, 100, 1), 90)
    store.db.execute("DROP TABLE trades")
    with pytest.raises(sqlite3.OperationalError):
        store.close_position(pos, Fill(1, 100, 1), "x")
    assert store.positions() and store.number("cash") == 899


def test_live_mode_needs_explicit_opt_in(cfg, monkeypatch):
    live_cfg = dataclasses.replace(cfg, mode="live")
    for name in ("I_ACCEPT_LIVE_TRADING_RISK", "EXCHANGE_API_KEY", "EXCHANGE_API_SECRET"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(config.ConfigError, match="I_ACCEPT"):
        config.validate(live_cfg)
    monkeypatch.setenv("I_ACCEPT_LIVE_TRADING_RISK", "yes")
    with pytest.raises(config.ConfigError, match="API_KEY"):
        config.validate(live_cfg)


def test_telegram_failure_is_quiet_and_retried(monkeypatch, caplog):
    telegram = Telegram("SECRET", "1")

    def down(url, **_):
        raise requests.ConnectionError(url)

    monkeypatch.setattr(requests, "post", down)
    telegram.send("hello")
    assert len(telegram.outbox) == 1 and "SECRET" not in caplog.text

    class Ok:
        def json(self):
            return {"ok": True}

    monkeypatch.setattr(requests, "post", lambda url, **_: Ok())
    telegram.retry_at = 0
    telegram.flush()
    assert not telegram.outbox


def test_candles_are_paged_and_exclude_the_open_one(cfg):
    history = walk(1000)

    class Paged:
        def fetch_ohlcv(self, _s, _tf, since, limit):
            return [c for c in history if c[0] >= since][:300]

    got = Market(Paged(), cfg).candles(SYM, 800, now_ms=999 * STEP + 5)
    assert [c[0] for c in got] == [i * STEP for i in range(199, 999)]


# Backtest ---------------------------------------------------------------


def test_backtest_charges_costs_and_adds_up(cfg):
    candles = walk(4000, seed=2)
    real = backtest.run(candles, cfg)
    free = backtest.run(
        candles, dataclasses.replace(cfg, costs=config.Costs(fee=0.0, slippage=0.0))
    )
    assert real.trades and real.final < free.final
    assert real.final == pytest.approx(cfg.capital + sum(real.trades))


def test_backtest_on_random_prices_finds_no_edge(cfg):
    """A profit on pure noise would mean the backtest is cheating."""
    free = dataclasses.replace(cfg, costs=config.Costs(fee=0.0, slippage=0.0))
    returns = [backtest.run(walk(3000, seed=s, drift=-0.015**2 / 2), free).final / 1000 - 1
               for s in range(60)]
    mean = sum(returns) / len(returns)
    spread = (sum((r - mean) ** 2 for r in returns) / len(returns)) ** 0.5
    assert abs(mean) < 3 * spread / len(returns) ** 0.5
