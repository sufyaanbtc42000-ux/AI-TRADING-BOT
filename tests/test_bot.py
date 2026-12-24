import dataclasses
import json
import math
import random
import sqlite3
import time

import ccxt
import pytest
import requests

from bot import __main__ as cli
from bot import backtest, config, engine as engine_module, exchange as exchange_module
from bot.engine import Engine
from bot.exchange import LiveBroker, Market, PaperBroker, Rejected, Unknown
from bot.store import Fill, Store
from bot.strategy import Signal, position_size, signals
from bot.telegram import Telegram

STEP = 14_400_000
SYM = "BTC/USD"


DEFAULTS = config.ROOT / "config.default.toml"


@pytest.fixture
def cfg(defaults):
    return dataclasses.replace(defaults, symbols=[SYM])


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

    def load_markets(self, reload=False):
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
        monkeypatch.setattr(Engine, "_now_ms", staticmethod(lambda: self.now))
        self.market.candles = lambda _s, n, _now=None: [[self.now - STEP - self.now % STEP]] * n
        self.market.refresh = lambda: None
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
    assert rig.pos is None and any("stop-loss hit" in m for m in rig.messages)


def test_changed_capital_restarts_the_accounts(cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    store = cli.open_store(cfg)
    store.open_position(SYM, Fill(2.0, 200.0, 0.8), 95.0)
    store.db.close()
    assert "Capital changed" not in capsys.readouterr().out

    bigger = dataclasses.replace(cfg, capital=2500.0)
    store = cli.open_store(bigger)
    assert "Capital changed from 1,000.00 to 2,500.00 USD" in capsys.readouterr().out
    assert store.number("cash") == pytest.approx(2500 - 200.8)
    assert [store.number(k) for k in ("initial", "peak", "day_start")] == [2500.0] * 3
    store.db.close()
    cli.open_store(bigger).db.close()
    assert "Capital changed" not in capsys.readouterr().out


def test_daily_loss_limit_stays_on_after_the_price_bounces(rig):
    rig.engine.tick()
    rig.store.set(cash="960.0")
    rig.engine.tick()
    rig.store.set(cash="990.0")  # most of the loss is recovered
    rig.tick(enter=True)
    assert rig.pos is None and "daily loss" in rig.messages[-1]
    rig.now += 86_400_000
    rig.tick(enter=True)
    assert rig.pos


def test_stop_filled_while_the_pc_was_off_is_booked_before_the_limits(live):
    live.tick(enter=True)
    live.client.fill(live.pos.stop_id, 95)  # the PC is off; the price then recovers
    live.now += 3 * 86_400_000
    live.tick(price=140)
    assert live.pos is None
    # Not counted: 2 coins at 140 that were already sold at 95.
    assert live.store.number("peak") == pytest.approx(1000)
    assert live.store.number("day_start") == pytest.approx(live.store.number("cash"))
    assert live.store.number("cash") < 995


def test_frozen_alert_gives_a_command_that_works_from_the_project_folder(live):
    live.client.fail_create = lambda side, _p: ccxt.RequestTimeout("lost")
    live.tick(enter=True)
    assert f"{engine_module.CLI} resolve {SYM}" in live.messages[-1]


def test_halt_alert_gives_a_command_that_works_from_the_project_folder(rig):
    rig.engine.tick()
    rig.store.set(cash="800.0")
    rig.now += 86_400_000
    rig.engine.tick()
    assert any(f"{engine_module.CLI} resume" in m for m in rig.messages)
    assert engine_module.CLI.startswith(".venv")


def test_start_message_values_positions_at_todays_price(rig, monkeypatch):
    rig.tick(enter=True)
    rig.engine.prices.clear()  # as after a restart
    rig.client.last = 150.0
    rig.messages.clear()
    monkeypatch.setattr(rig.engine, "tick", lambda: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        rig.engine.run()
    assert "now 150" in rig.messages[0] and "Equity 1,09" in rig.messages[0]


def test_no_new_candle_from_the_exchange_is_reported(rig):
    rig.tick()
    rig.messages.clear()
    stale = [[rig.now - STEP]] * 600  # the newest candle now, and still the newest later
    rig.market.candles = lambda _s, _n, _now=None: stale
    rig.now += STEP + 5 * 60_000
    rig.engine.tick()
    assert not any("no new" in m for m in rig.messages)  # five minutes late is normal
    rig.now += 15 * 60_000
    rig.engine.tick()
    rig.engine.tick()
    late = [m for m in rig.messages if "no new 4h candle" in m]
    assert len(late) == 1


def test_pause_survives_resume_of_nothing_and_drawdown_resume_resets_peak(rig, monkeypatch):
    monkeypatch.setattr(cli, "open_store", lambda _cfg: rig.store)
    rig.engine.tick()
    cli.cmd_pause(rig.cfg, None)
    rig.tick(enter=True)
    assert rig.pos is None and "paused by you" in rig.messages[-1]
    peak = rig.store.number("peak")
    cli.cmd_resume(rig.cfg, None)
    assert rig.store.number("peak") == peak  # a pause is not a drawdown: keep the peak
    rig.tick(enter=True)
    assert rig.pos


def test_pause_does_not_hide_a_drawdown_halt(rig, monkeypatch, capsys):
    monkeypatch.setattr(cli, "open_store", lambda _cfg: rig.store)
    rig.store.set(halted=engine_module.DRAWDOWN)
    cli.cmd_pause(rig.cfg, None)
    assert rig.store.get("halted") == engine_module.DRAWDOWN
    assert f"already off in {rig.cfg.mode} mode" in capsys.readouterr().out


def test_resume_typed_during_a_loop_is_not_undone(rig):
    """The loop reads "halted" before it touches the peak, and never lowers the peak."""
    rig.engine.tick()
    rig.store.set(halted=engine_module.DRAWDOWN, cash="800.0")
    real = rig.store.raise_peak

    def resume_in_the_middle(equity):
        rig.store.set(halted="", peak="0.0")  # what "resume" does
        real(equity)

    rig.store.raise_peak = resume_in_the_middle
    rig.engine.tick()
    assert rig.store.get("halted") == "" and rig.store.number("peak") == 800


def test_trouble_that_comes_back_is_reported_again_at_once(live):
    live.telegram.send_once = lambda key, text, every=6 * 3600: Telegram.send_once(
        live.telegram, key, text, every
    )
    live.tick(enter=True)
    live.messages.clear()
    good = live.client.fetch_order
    bad = lambda *_a: (_ for _ in ()).throw(ccxt.AuthenticationError("key expired"))
    for fetch_order, expected in ((bad, 1), (bad, 1), (good, 1), (bad, 2)):
        live.client.fetch_order = fetch_order
        live.engine.tick()
        assert len([m for m in live.messages if "key expired" in m]) == expected


def test_a_wrong_pc_clock_is_reported_and_the_exchange_clock_is_used(rig, monkeypatch):
    monkeypatch.setattr(Engine, "clock_ms", 0)  # put back after the test
    rig.market.clock_error = lambda: -2 * 3600_000  # this PC is two hours fast
    rig.engine.tick()
    assert Engine.clock_ms == -2 * 3600_000
    assert any("clock is 120 minutes fast" in m for m in rig.messages)
    rig.market.clock_error = lambda: 400  # corrected: small differences are ignored
    rig.engine.tick()  # the very next round, not a day later
    assert Engine.clock_ms == 0


def test_a_clock_that_goes_wrong_while_the_bot_runs_is_noticed_within_the_hour(rig, monkeypatch):
    monkeypatch.setattr(Engine, "clock_ms", 0)
    clock = [0.0]
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: clock[0])
    looks = []

    def clock_error():
        looks.append(clock[0])
        return 0 if clock[0] < 1800 else 3_600_000  # an hour slow from the 30th minute on

    rig.market.clock_error = clock_error
    for _ in range(61):
        rig.engine.tick()
        clock[0] += 60
    assert looks == [0.0, 3600.0]  # not on every round while the clock is right
    assert Engine.clock_ms == 3_600_000 and any("60 minutes slow" in m for m in rig.messages)
    rig.engine.tick()
    assert len(looks) == 3  # and on every round while it is wrong


def test_engine_time_follows_the_exchange_clock(monkeypatch):
    monkeypatch.setattr(Engine, "clock_ms", -7_200_000)
    monkeypatch.setattr(engine_module.time, "time", lambda: 1_000_000.0)
    assert Engine._now_ms() == 1_000_000_000 - 7_200_000


def test_clock_error_is_measured_against_the_exchange(cfg, monkeypatch):
    client = FakeClient()
    market = Market(client, cfg)
    assert market.clock_error() is None  # an exchange that does not tell its time
    client.has = {"fetchTime": True}
    monkeypatch.setattr(exchange_module.time, "time", lambda: 5_000.0)
    client.fetch_time = lambda: 5_000_000 + 90_000
    assert market.clock_error() == 90_000


def test_a_clock_set_back_does_not_stall_requests(cfg, monkeypatch):
    client = exchange_module.connect(cfg)
    waits = []
    monkeypatch.setattr(time, "sleep", waits.append)
    # The last request was stamped an hour ahead: the PC clock has been set back since.
    client.lastRestRequestTimestamp = client.milliseconds() + 3_600_000
    client.throttle()
    assert waits and max(waits) <= client.rateLimit / 1000
    waits.clear()
    client.lastRestRequestTimestamp = client.milliseconds() - 60_000  # the usual case
    client.throttle()
    assert not waits


def test_one_bad_minute_does_not_end_the_bot(rig, monkeypatch):
    calls = []

    def tick():
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        if len(calls) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(rig.engine, "tick", tick)
    monkeypatch.setattr(engine_module.time, "sleep", lambda _s: None)
    with pytest.raises(KeyboardInterrupt):
        rig.engine.run()
    assert len(calls) == 3 and any("database is locked" in m for m in rig.messages)


def test_outage_is_reported_then_repeated_every_six_hours_then_recovery(rig, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: clock[0])
    from bot import telegram as telegram_module

    monkeypatch.setattr(telegram_module.time, "monotonic", lambda: clock[0])
    rig.telegram.send_once = lambda key, text, every=6 * 3600: Telegram.send_once(
        rig.telegram, key, text, every
    )
    rig.tick(enter=True)
    rig.store.set_stop(SYM, None)
    rig.client.last = ccxt.ExchangeNotAvailable("maintenance")
    rig.messages.clear()
    for _ in range(12):
        clock[0] += 60
        rig.engine.tick()
    assert len(rig.messages) == 1 and "maintenance" in rig.messages[0]
    assert f"No stop-loss in place right now: {SYM}" in rig.messages[0]
    clock[0] += 6 * 3600
    rig.engine.tick()
    assert len(rig.messages) == 2 and "minutes. Still retrying" in rig.messages[1]
    rig.client.last = 100.0
    rig.engine.tick()
    rig.engine.tick()
    assert len(rig.messages) == 3 and "working again" in rig.messages[2]


def test_a_key_that_stops_working_is_noticed_even_with_nothing_to_trade(live, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: clock[0])
    calls = []
    working = live.client.fetch_balance

    def balance():
        calls.append(clock[0])
        return working()

    live.client.fetch_balance = balance
    for _ in range(61):  # an hour of quiet loops: one look at the start, one an hour later
        live.engine.tick()
        clock[0] += 60
    assert calls == [0.0, 3600.0] and not live.messages

    def refused():
        raise ccxt.AuthenticationError('kraken {"error":["EAPI:Invalid key"]}')

    live.client.fetch_balance = refused
    clock[0] += 3600
    live.engine.tick()
    live.engine.tick()
    assert len(live.messages) == 1 and "cannot trade" in live.messages[0]
    assert "EAPI:Invalid key" in live.messages[0]
    live.client.fetch_balance = working  # fixed: the next problem is reported at once
    live.engine.tick()
    live.client.fetch_balance = refused
    clock[0] += 3600
    live.engine.tick()
    assert len(live.messages) == 2


def test_an_account_that_cannot_be_reached_counts_as_an_outage(live, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: clock[0])

    def unreachable():
        raise ccxt.DDoSProtection('binance {"code":-2015,"msg":"Invalid API-key, IP, or permissions"}')

    live.client.fetch_balance = unreachable
    for _ in range(7):
        live.engine.tick()
        clock[0] += 60
    assert len(live.messages) == 1
    assert "not been working for the account" in live.messages[0] and "-2015" in live.messages[0]


def test_paper_mode_never_asks_for_the_account(cfg, monkeypatch):
    paper = Rig(cfg, False, monkeypatch)
    paper.client.fetch_balance = lambda: (_ for _ in ()).throw(AssertionError("asked"))
    paper.tick(enter=True)
    assert paper.pos


def test_account_calls_failing_while_prices_work_is_an_outage_too(live, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: clock[0])
    live.tick(enter=True)
    live.messages.clear()
    live.client.fetch_order = lambda *_a: (_ for _ in ()).throw(ccxt.InvalidNonce("clock"))
    for _ in range(7):
        clock[0] += 60
        live.engine.tick()
    assert len(live.messages) == 1 and "clock" in live.messages[0]
    assert f"Check on the exchange that one is still open for: {SYM}" in live.messages[0]


def test_a_position_whose_pair_left_the_config_is_still_managed(rig):
    rig.tick(enter=True)
    rig.engine.cfg = dataclasses.replace(rig.cfg, symbols=["ETH/USD"])
    rig.client.fetch_ticker = lambda s: {"last": 100.0 if s == SYM else None}
    rig.tick(exit=True)
    assert rig.pos is None and rig.store.trade_stats()[0] == 1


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


def test_stop_refused_while_coins_settle_is_retried_before_selling(live, monkeypatch):
    monkeypatch.setattr(engine_module.time, "sleep", lambda _s: None)
    refusals = [ccxt.InsufficientFunds("not settled"), ccxt.InsufficientFunds("not settled")]
    live.client.fail_create = lambda _side, params: refusals.pop() if params and refusals else None
    live.tick(enter=True)
    assert live.pos and live.client.orders[live.pos.stop_id]["status"] == "open"
    assert live.store.trade_stats()[0] == 0


def test_busy_exchange_is_retried_next_loop_without_freezing(live):
    live.client.fail_create = lambda _side, _params: ccxt.DDoSProtection("slow down")
    live.tick(enter=True)
    assert live.pos is None and not live.store.pending()
    live.client.fail_create = None
    live.engine.tick()  # same candle, same signal
    assert live.pos and live.pos.stop_id


def test_resolve_after_a_lost_buy_does_not_buy_again_on_the_same_signal(live, monkeypatch, capsys):
    monkeypatch.setattr(cli, "open_store", lambda _cfg: live.store)
    live.client.fail_create = lambda side, _p: ccxt.RequestTimeout("lost") if side == "buy" else None
    live.tick(enter=True)
    assert SYM in live.store.pending()
    live.client.fail_create = None
    answer = {"symbol": SYM, "sold_at": None, "still_held": False, "not_held": True}
    cli.cmd_resolve(live.cfg, type("Args", (), answer))
    sent = len(live.client.sent)
    live.engine.tick()
    assert not live.store.pending() and len(live.client.sent) == sent
    live.tick(enter=True)  # the next candle may trade again
    assert live.pos


def resolve(rig, monkeypatch, symbol, **answer):
    monkeypatch.setattr(cli, "open_store", lambda _cfg: rig.store)
    args = {"symbol": symbol, "sold_at": None, "still_held": False, "not_held": False, **answer}
    cli.cmd_resolve(rig.cfg, type("Args", (), args))


def test_a_forced_sale_after_resolve_is_not_followed_by_a_second_buy(live, monkeypatch):
    """The answer to the stop-loss order was lost, and the price fell below the stop meanwhile."""
    monkeypatch.setattr(engine_module.time, "sleep", lambda _s: None)
    live.client.fail_create = lambda _side, params: ccxt.RequestTimeout("lost") if params else None
    live.tick(enter=True)
    assert live.pos and SYM in live.store.pending()
    resolve(live, monkeypatch, SYM, still_held=True)
    refuse = lambda _side, params: ccxt.InvalidOrder("would trigger immediately") if params else None
    live.client.fail_create = refuse
    live.engine.tick()  # same candle: the stop is refused, so the bot sells
    assert live.pos is None and live.store.trade_stats()[0] == 1
    assert [side for side, _qty, params in live.client.sent if not params] == ["buy", "sell"]


def test_a_power_cut_while_buying_does_not_lead_to_a_second_buy(live):
    class PowerCut(BaseException):
        pass

    def cut(side, _params):
        raise PowerCut

    live.client.fail_create = cut
    with pytest.raises(PowerCut):
        live.tick(enter=True)
    live.client.fail_create = None
    restarted = Engine(live.cfg, live.store, live.market, live.engine.broker, live.telegram)
    restarted.tick()
    assert SYM in live.store.pending() and any("ACTION NEEDED" in m for m in live.messages)
    live.store.clear_pending(SYM)  # even if the freeze were lifted without "resolve"
    restarted.tick()
    assert live.pos is None and len(live.client.sent) == 1


def test_a_buy_goes_by_the_rules_the_exchange_has_today(rig):
    reloads = []
    rig.market.refresh = lambda: reloads.append(1)
    rig.tick()
    rig.tick()  # past midnight, when the rules are reloaded anyway
    reloads.clear()
    rig.tick()
    assert not reloads  # not on every round
    rig.tick(enter=True)
    assert rig.pos and len(reloads) == 1


def test_a_buy_waits_if_the_rules_cannot_be_read(rig):
    def unreachable():
        raise ccxt.NetworkError("no route")

    rig.market.refresh = unreachable
    rig.tick(enter=True)
    assert not rig.pos and not rig.client.sent
    rig.market.refresh = lambda: None
    rig.engine.tick()  # the same candle, a minute later
    assert rig.pos


def test_selling_now_is_said_once_while_the_sale_cannot_go_out(live):
    live.tick(enter=True)
    live.store.set_stop(SYM, None)  # the stop is gone, and the price is already below it
    live.client.last = 90.0

    def busy(_side, params):
        if params:
            return ccxt.InvalidOrder("Stop price would trigger immediately")
        return ccxt.DDoSProtection("slow down")

    live.client.fail_create = busy
    live.messages.clear()
    for _ in range(10):
        live.engine.tick()
    assert sum("selling now" in m for m in live.messages) == 1
    live.client.fail_create = lambda _side, params: ccxt.InvalidOrder("too late") if params else None
    live.engine.tick()  # the exchange takes the sale
    assert not live.pos and any(m.startswith("SELL") for m in live.messages)
    live.tick(enter=True)  # bought again, and again no stop-loss is possible
    assert sum("selling now" in m for m in live.messages) == 2  # a new case is said again


def test_a_refused_stop_is_tried_again_by_the_new_rules(live):
    rules = {"old": True}
    live.market.refresh = lambda: rules.update(old=False)

    def refuse_by_old_rules(_side, params):
        if params and rules["old"]:
            return ccxt.InvalidOrder("EOrder:Invalid price:BTC/USD price can only be specified up to 0 decimals")

    live.tick(enter=True)
    rules["old"] = True  # the exchange changes its rules while the bot holds the coin
    live.store.set_stop(SYM, None)
    live.client.fail_create = refuse_by_old_rules
    live.engine.tick()
    assert live.pos and live.pos.stop_id  # kept, with a stop-loss, and not sold
    assert not any("SELL" in m for m in live.messages)


def test_a_pair_that_freezes_again_right_after_resolve_is_announced_again(live, monkeypatch):
    lost = lambda _side, params: ccxt.RequestTimeout("lost") if params else None
    live.client.fail_create = lost
    live.tick(enter=True)  # bought, but the stop-loss order got no answer
    live.engine.tick()
    assert sum("ACTION NEEDED" in m for m in live.messages) == 1
    resolve(live, monkeypatch, SYM, still_held=True)
    live.engine.tick()  # the new stop-loss order gets no answer either
    live.engine.tick()
    assert SYM in live.store.pending()
    assert sum("ACTION NEEDED" in m for m in live.messages) == 2


def test_resolve_accepts_the_pair_in_small_letters(live, monkeypatch, capsys):
    live.client.fail_create = lambda side, _p: ccxt.RequestTimeout("lost") if side == "buy" else None
    live.tick(enter=True)
    resolve(live, monkeypatch, SYM.lower(), not_held=True)
    assert "Unfrozen." in capsys.readouterr().out and not live.store.pending()


def test_resolve_can_record_a_sale_of_a_pair_that_is_not_frozen(live, monkeypatch, capsys):
    """The way out when a pair the bot holds is gone from the exchange."""
    live.tick(enter=True)
    resolve(live, monkeypatch, SYM)
    assert f"{SYM} is not frozen." in capsys.readouterr().out and live.pos
    resolve(live, monkeypatch, SYM, still_held=True)
    assert live.pos.stop_id  # nothing changed: only a sale can be recorded
    resolve(live, monkeypatch, SYM, sold_at=110.0)
    out = capsys.readouterr().out
    assert "Recorded as sold" in out and "stop order is still open" in out
    assert live.pos is None and live.store.trade_stats()[0] == 1
    sent = len(live.client.sent)
    live.engine.tick()  # and the signal that bought it is not used again
    assert live.pos is None and len(live.client.sent) == sent


def test_cancelled_stop_is_replaced(live):
    live.tick(enter=True)
    old = live.pos.stop_id
    live.client.orders[old]["status"] = "canceled"
    live.engine.tick()
    assert live.pos.stop_id != old
    assert live.client.orders[live.pos.stop_id]["status"] == "open"


def test_auto_earn_balance_counts_as_free_money(live):
    live.client.fetch_balance = lambda: {"USD": {"free": 10.0}, "USD.F": {"free": 990.5}}
    assert exchange_module.free_balance(live.client, "USD") == pytest.approx(1000.5)
    live.client.fetch_balance = lambda: {"USD": {"free": 10.0}}
    assert exchange_module.free_balance(live.client, "USD") == 10


def test_too_small_to_sell_again_is_not_bought(cfg):
    """Binance takes its fee in coins, which can leave less than its minimum order."""

    class Tiny:
        def load_markets(self, reload=False):
            pass

        def market(self, _s):
            return {"limits": {"amount": {"min": 0.00001}, "cost": {"min": 5}}}

        def amount_to_precision(self, _s, qty):
            floored = math.floor(qty * 1e5 + 1e-9) / 1e5
            if not floored:
                raise ccxt.InvalidOrder("zero")
            return f"{floored:.5f}"

    market = Market(Tiny(), dataclasses.replace(cfg, costs=config.Costs(fee=0.001, slippage=0)))
    assert market.round_qty("BTC/USDT", 0.00005, 120_000) == 0  # 6 USDT, 0.00004 left: 4.80
    assert market.round_qty("BTC/USDT", 0.00007, 120_000) == 0.00007  # 0.00006 left: 7.20
    assert market.round_qty("BTC/USDT", 0.000001, 120_000) == 0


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


RAW_ERRORS = [
    # exchange, http status, body, what the bot must conclude
    ("kraken", 200, '{"error":["EOrder:Insufficient funds"]}', "refused"),
    ("kraken", 200, '{"error":["EOrder:Orders limit exceeded"]}', "refused"),
    ("kraken", 200, '{"error":["EGeneral:Invalid arguments:volume minimum not met"]}', "refused"),
    ("kraken", 200, '{"error":["EGeneral:Permission denied"]}', "refused"),
    ("kraken", 200, '{"error":["EAPI:Invalid key"]}', "refused"),
    ("kraken", 200, '{"error":["EAPI:Invalid signature"]}', "refused"),
    ("kraken", 200, '{"error":["EService:Market in cancel_only mode"]}', "busy"),
    ("kraken", 200, '{"error":["EService:Market in post_only mode"]}', "busy"),
    ("kraken", 200, '{"error":["EService:Market in limit_only mode"]}', "busy"),
    ("kraken", 200, '{"error":["ETrade:Locked"]}', "unknown"),
    ("kraken", 200, '{"error":["EAPI:Rate limit exceeded"]}', "busy"),
    ("kraken", 200, '{"error":["EAPI:Invalid nonce"]}', "busy"),
    ("kraken", 200, '{"error":["EService:Unavailable"]}', "unknown"),
    ("kraken", 200, '{"error":["EService:Timeout"]}', "unknown"),
    ("kraken", 200, '{"error":["EService:Deadline elapsed"]}', "unknown"),
    ("kraken", 200, '{"error":["EGeneral:Internal error"]}', "unknown"),
    ("kraken", 200, '{"error":["ESomething:Never seen before"]}', "unknown"),
    ("kraken", 502, "<html>Bad Gateway</html>", "unknown"),
    ("kraken", 504, "<html>Gateway Timeout</html>", "unknown"),
    ("binance", 400, '{"code":-2010,"msg":"Account has insufficient balance for requested action."}', "refused"),
    ("binance", 400, '{"code":-1013,"msg":"Filter failure: NOTIONAL"}', "refused"),
    ("binance", 400, '{"code":-1013,"msg":"Filter failure: LOT_SIZE"}', "refused"),
    ("binance", 400, '{"code":-2010,"msg":"Stop price would trigger immediately."}', "refused"),
    ("binance", 401, '{"code":-2015,"msg":"Invalid API-key, IP, or permissions for action."}', "refused"),
    ("binance", 400, '{"code":-1021,"msg":"Timestamp for this request is outside of the recvWindow."}', "busy"),
    ("binance", 429, '{"code":-1003,"msg":"Too many requests."}', "busy"),
    ("binance", 418, '{"code":-1003,"msg":"IP banned."}', "busy"),
    ("binance", 503, '{"code":-1008,"msg":"Server is currently overloaded."}', "unknown"),
    ("binance", 400, '{"code":-1007,"msg":"Timeout waiting for response from backend server. Send status unknown; execution status unknown."}', "unknown"),
    ("binance", 400, '{"code":-1006,"msg":"An unexpected response was received from the message bus. Execution status unknown."}', "unknown"),
    ("binance", 500, '{"code":-1000,"msg":"An unknown error occurred while processing the request."}', "unknown"),
    ("binance", 502, "<html>Bad Gateway</html>", "unknown"),
]


@pytest.mark.parametrize("name,status,body,expected", RAW_ERRORS)
def test_only_a_clear_refusal_counts_as_not_executed(name, status, body, expected, cfg):
    symbol = "BTC/USD" if name == "kraken" else "BTC/USDT"
    cfg = dataclasses.replace(cfg, symbols=[symbol])
    client = offline(name, cfg, symbol, {"orderTypes": ["MARKET", "STOP_LOSS"]})

    reply = requests.Response()
    reply.status_code, reply._content, reply.reason = status, body.encode(), "reason"
    client.session.request = lambda *_a, **_k: reply
    store = Store(":memory:", 1000)
    broker = LiveBroker(client, cfg, store)
    pos = store.open_position(symbol, Fill(0.01, 1000.0, 1.0), 95000.0)
    try:
        broker.place_stop(pos)
        outcome = "sent"
    except Rejected:
        outcome = "refused"
    except Unknown:
        outcome = "unknown"
    except ccxt.OperationFailed as e:
        assert isinstance(e, exchange_module.BUSY)
        outcome = "busy"
    assert outcome == expected
    # Only an unclear answer freezes the pair. The others are safe to try again.
    assert bool(store.pending()) == (expected == "unknown")


def test_orders_ask_kraken_for_fees_in_quote_currency(cfg, monkeypatch):
    client = offline("kraken", cfg, SYM, {})
    bodies = []

    def capture(url, method="GET", headers=None, body=None):
        bodies.append(body)
        raise ccxt.RequestTimeout("captured")

    monkeypatch.setattr(client, "fetch", capture)
    store = Store(":memory:", 1000)
    broker = LiveBroker(client, cfg, store)
    pos = store.open_position(SYM, Fill(0.01, 1000.0, 1.0), 95000.0)
    for action in (lambda: broker.place_stop(pos), lambda: broker._submit(SYM, "buy", 0.01, None, {})):
        with pytest.raises(Unknown):
            action()
        assert "oflags=fciq" in bodies[-1]


class Site:
    """Answers HTTP requests the way an exchange's servers do, and records them."""

    def __init__(self, client, replies):
        self.replies = replies
        self.asked = []
        client.session.request = self.request

    def request(self, method, url, data=None, **_kwargs):
        path, _, query = url.split("://")[1].partition("/")[2].partition("?")
        body = data.decode() if isinstance(data, bytes) else data
        self.asked.append((f"/{path}", body or query))
        answer = self.replies[f"/{path}"]
        reply = requests.Response()
        reply.status_code, reply.reason = 200, "OK"
        reply._content = json.dumps(answer(query) if callable(answer) else answer).encode()
        return reply


def run_check(cfg, client, tmp_path, monkeypatch, capsys, spent=0.0, telegram=None):
    monkeypatch.setattr(cli, "connect", lambda _cfg: client)
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setattr(Telegram, "call", telegram or (lambda *_a, **_k: {"ok": True}))
    if spent:
        store = cli.open_store(cfg)
        store.open_position(cfg.symbols[0], Fill(1.0, spent, 0.0), 1.0)
        store.db.close()
    with pytest.raises(SystemExit) as exit_:
        cli.cmd_check(cfg, None)
    return exit_.value.code, capsys.readouterr().out


def kraken_site(cfg, **changes):
    client = offline("kraken", cfg, SYM, {})
    client.currencies_by_id = {"ZUSD": {"id": "ZUSD", "code": "USD"}}
    now = int(time.time())
    return client, Site(client, {
        "/0/public/Ticker": {"error": [], "result": {"BTCUSD": {"c": ["100.0", "1"]}}},
        "/0/public/Time": lambda query: {"error": [], "result": {"unixtime": int(time.time())}},
        "/0/public/OHLC": lambda query: {"error": [], "result": {"BTCUSD": [
            [t, "100", "101", "99", "100", "100", "1", 5]
            for t in range(now - now % 14400 - 700 * 14400, now, 14400)
        ]}},
        "/0/private/BalanceEx": {"error": [], "result": {"ZUSD": {"balance": "850", "hold_trade": "0"}}},
        "/0/private/OpenOrders": {"error": [], "result": {"open": {}}},
        "/0/private/ClosedOrders": {"error": [], "result": {"closed": {}, "count": 0}},
        "/0/private/AddOrder": {"error": [], "result": {"descr": {"order": "buy 2.5 BTCUSD"}}},
        "/0/private/CancelOrder": {"error": [], "result": {"count": 1}},
    } | changes)


def test_check_tries_every_kraken_permission_and_places_no_order(cfg, tmp_path, monkeypatch, capsys):
    live_cfg = dataclasses.replace(cfg, mode="live")
    client, site = kraken_site(live_cfg)
    # The bot has already spent 200 of its 1000, so 850 free is plenty.
    code, out = run_check(live_cfg, client, tmp_path, monkeypatch, capsys, spent=200.0)
    assert code == 0 and "FAIL" not in out, out
    assert "OK    API key: 850.00 USD free" in out
    for name in ("Reading open orders", "Reading closed orders", "Placing orders", "Cancelling orders"):
        assert f"OK    {name}: allowed" in out
    cancels = [body for path, body in site.asked if path == "/0/private/CancelOrder"]
    assert len(cancels) == 1 and "txid=OAAAAA-AAAAA-AAAAAA" in cancels[0]  # no such order
    orders = [body for path, body in site.asked if path == "/0/private/AddOrder"]
    assert len(orders) == 1
    # Kraken only checks it ("validate"), and at half the price it could not fill anyway.
    assert "validate=true" in orders[0] and "ordertype=limit" in orders[0]
    assert "price=50" in orders[0] and "type=buy" in orders[0]


def test_check_names_the_kraken_permission_that_is_missing(cfg, tmp_path, monkeypatch, capsys):
    live_cfg = dataclasses.replace(cfg, mode="live")
    denied = {"error": ["EGeneral:Permission denied"]}
    client, _site = kraken_site(
        live_cfg, **{"/0/private/ClosedOrders": denied, "/0/private/AddOrder": denied}
    )
    code, out = run_check(live_cfg, client, tmp_path, monkeypatch, capsys)
    assert code == 1
    assert "OK    Reading open orders" in out
    assert "FAIL  Reading closed orders: the API key may not do this" in out
    assert "FAIL  Placing orders: the API key may not do this" in out
    assert "FAIL  API key: 850.00 USD free in the account, but the bot counts on 1000.00" in out


def test_check_notices_a_key_that_may_not_cancel_orders(cfg, tmp_path, monkeypatch, capsys):
    live_cfg = dataclasses.replace(cfg, mode="live")
    denied = {"error": ["EGeneral:Permission denied"]}
    client, _site = kraken_site(live_cfg, **{"/0/private/CancelOrder": denied})
    code, out = run_check(live_cfg, client, tmp_path, monkeypatch, capsys, spent=200.0)
    assert code == 1 and "OK    Placing orders: allowed" in out
    assert "FAIL  Cancelling orders: the API key may not do this" in out
    # With the permission, Kraken answers that it knows no such order.
    unknown = {"error": ["EOrder:Unknown order"]}
    client, _site = kraken_site(live_cfg, **{"/0/private/CancelOrder": unknown})
    code, out = run_check(live_cfg, client, tmp_path, monkeypatch, capsys)
    assert "OK    Cancelling orders: allowed" in out


def test_a_key_that_may_not_cancel_is_named_when_the_bot_wants_to_sell(live):
    live.tick(enter=True)

    def denied(_oid, _symbol):
        raise ccxt.PermissionDenied('kraken {"error":["EGeneral:Permission denied"]}')

    live.client.cancel_order = denied
    live.tick(exit=True)
    assert live.pos and live.pos.stop_id  # still held, and its stop-loss still rests
    assert any("PermissionDenied" in m and "Permission denied" in m for m in live.messages)


def test_check_does_not_fail_over_a_few_cents(cfg, tmp_path, monkeypatch, capsys):
    live_cfg = dataclasses.replace(cfg, mode="live")
    nearly = {"error": [], "result": {"ZUSD": {"balance": "999.60", "hold_trade": "0"}}}
    client, _site = kraken_site(live_cfg, **{"/0/private/BalanceEx": nearly})
    code, out = run_check(live_cfg, client, tmp_path, monkeypatch, capsys)
    assert code == 0 and "OK    API key: 999.60 USD free" in out, out


def test_check_notices_a_wrong_pc_clock(cfg, tmp_path, monkeypatch, capsys):
    two_hours_ago = lambda query: {"error": [], "result": {"unixtime": int(time.time()) - 7200}}
    client, _site = kraken_site(cfg, **{"/0/public/Time": two_hours_ago})
    code, out = run_check(cfg, client, tmp_path, monkeypatch, capsys)
    assert code == 1 and "FAIL  PC clock: it is 720" in out and "seconds fast" in out


def test_check_says_so_if_kraken_ever_placed_the_trial_order(cfg, tmp_path, monkeypatch, capsys):
    live_cfg = dataclasses.replace(cfg, mode="live")
    placed = {"error": [], "result": {"descr": {"order": "buy"}, "txid": ["OAAAAA-BBBBB-CCCCCC"]}}
    client, site = kraken_site(live_cfg, **{"/0/private/AddOrder": placed})
    code, out = run_check(live_cfg, client, tmp_path, monkeypatch, capsys, spent=200.0)
    assert code == 1 and "FAIL  Placing orders: Kraken placed test order OAAAAA-BBBBB-CCCCCC" in out
    cancelled = [body for path, body in site.asked if path == "/0/private/CancelOrder"]
    assert any("txid=OAAAAA-BBBBB-CCCCCC" in body for body in cancelled)


@pytest.mark.parametrize("key,expected", [
    ({"enableSpotAndMarginTrading": True, "enableWithdrawals": False}, "OK    Key permissions"),
    ({"enableSpotAndMarginTrading": False, "enableWithdrawals": False}, "the API key may not trade"),
    ({"enableSpotAndMarginTrading": True, "enableWithdrawals": True}, "can withdraw money"),
])
def test_check_reads_what_a_binance_key_may_do(key, expected, cfg, tmp_path, monkeypatch, capsys):
    live_cfg = dataclasses.replace(cfg, mode="live", exchange="binance", symbols=["BTC/USDT"])
    client = offline("binance", live_cfg, "BTC/USDT", {"orderTypes": ["MARKET", "STOP_LOSS"]})
    now = int(time.time() * 1000)
    site = Site(client, {
        "/api/v3/ticker/24hr": {"symbol": "BTCUSDT", "lastPrice": "100.0"},
        "/api/v3/time": lambda query: {"serverTime": int(time.time() * 1000)},
        "/api/v3/klines": lambda query: [
            [t, "100", "101", "99", "100", "1", t + STEP - 1, "100", 5, "0", "0", "0"]
            for t in range(now - now % STEP - 700 * STEP, now, STEP)
        ],
        "/api/v3/account": {"balances": [{"asset": "USDT", "free": "1200.5", "locked": "0"}]},
        "/sapi/v1/account/apiRestrictions": {"ipRestrict": False, "enableReading": True} | key,
    })
    code, out = run_check(live_cfg, client, tmp_path, monkeypatch, capsys)
    assert expected in out and (code == 0) == expected.startswith("OK"), out
    assert "OK    API key: 1200.50 USDT free" in out
    assert not [path for path, _b in site.asked if "order" in path.lower()]  # nothing is sent


def test_binance_requests_follow_the_exchange_clock_when_the_pc_clock_is_wrong(cfg, monkeypatch):
    monkeypatch.setenv("EXCHANGE_API_KEY", "k")
    monkeypatch.setenv("EXCHANGE_API_SECRET", "s")
    live_cfg = dataclasses.replace(cfg, mode="live", exchange="binance", symbols=["BTC/USDT"])
    client = exchange_module.connect(live_cfg)
    ahead = 4000  # the PC clock is four seconds fast
    urls = []

    def fetch(url, method="GET", headers=None, body=None):
        urls.append(url)
        if "/time" in url:
            return {"serverTime": client.milliseconds() - ahead}
        if "exchangeInfo" in url:
            return {"symbols": []}
        raise ccxt.RequestTimeout("captured")

    monkeypatch.setattr(client, "fetch", fetch)
    client.load_markets()
    assert all("api.binance.com/api/v3" in u for u in urls), urls  # spot only, nothing signed
    with pytest.raises(ccxt.RequestTimeout):
        client.privateGetAccount()
    stamp = int(urls[-1].split("timestamp=")[1].split("&")[0])
    assert -500 < stamp - (client.milliseconds() - ahead) < 500


def test_impossible_fee_is_replaced_by_an_estimate(live):
    order = {"side": "sell", "filled": 1.0, "cost": 100.0, "fees": [{"cost": 40.0, "currency": "USD"}]}
    assert live.engine.broker._fill(order, SYM) == Fill(1.0, 100.0, pytest.approx(0.4))
    order = {"side": "buy", "filled": 1.0, "cost": 100.0, "fees": [{"cost": 0.5, "currency": "BTC"}]}
    assert live.engine.broker._fill(order, SYM) == Fill(1.0, 100.0, pytest.approx(0.4))


# Storage, config, Telegram, market data ---------------------------------


def test_an_unexpected_error_is_reported_once_and_the_bot_starts_again(cfg, monkeypatch):
    starts, sent, closed = [], [], []

    def close(_self):
        closed.append(1)
        raise sqlite3.OperationalError("disk I/O error")  # even this must not end the bot

    class Flaky:
        store = type("Ledger", (), {"close": close})()

        def run(self):
            starts.append(1)
            if len(starts) < 4:
                raise sqlite3.OperationalError("disk I/O error")
            raise KeyboardInterrupt  # the user stops it

    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    monkeypatch.setattr(cli, "keep_running", lambda: None)
    monkeypatch.setattr(cli, "start", lambda _cfg, _telegram: Flaky())
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    monkeypatch.setattr(Telegram, "send", lambda _self, text: sent.append(text))
    cli.cmd_run(cfg, None)
    assert len(starts) == 4 and len(closed) == 4
    assert [m.split(":")[0] for m in sent] == [
        "Bot hit an unexpected error and is starting again",
        "Bot keeps stopping on an unexpected error (2 times in a row) and may not be trading",
        "Bot stopped by you",
    ]
    cli.single_instance().close()  # the lock was given back


def test_ctrl_c_waits_for_the_round_in_progress(live, monkeypatch, capfd):
    engine = live.engine
    assert not engine.ctrl_c()  # nothing in progress: no need to wait
    rounds = []

    def tick():
        rounds.append("began")
        assert engine.ctrl_c()  # pressed while an order is on its way: wait for it
        rounds.append("finished")

    monkeypatch.setattr(engine, "tick", tick)
    monkeypatch.setattr(engine_module.time, "sleep", lambda _s: pytest.fail("kept running"))
    with pytest.raises(KeyboardInterrupt):
        engine.run()
    assert rounds == ["began", "finished"] and not engine.working
    assert "Stopping when this step is done" in capfd.readouterr().out


def test_a_second_ctrl_c_does_not_wait_but_a_double_tap_is_one_press(live, monkeypatch, capfd):
    clock = [1000.0]
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: clock[0])
    live.engine.working = True
    assert live.engine.ctrl_c()
    clock[0] = 1001.9  # a double tap, or the key is still held down
    assert live.engine.ctrl_c()
    clock[0] = 1002.0
    assert not live.engine.ctrl_c()  # pressed again on purpose
    assert capfd.readouterr().out.count("Stopping when this step is done") == 1


def test_stopping_says_which_coins_may_have_no_stop_loss(cfg, monkeypatch):
    live_rig = Rig(cfg, True, monkeypatch)
    assert live_rig.engine.unprotected() == []
    live_rig.client.fail_create = lambda _side, params: ccxt.RequestTimeout("lost") if params else None
    live_rig.tick(enter=True)  # bought, and the stop-loss order got no answer
    assert live_rig.engine.unprotected() == [SYM]
    paper = Rig(cfg, False, monkeypatch)
    paper.tick(enter=True)
    paper.store.set_stop(SYM, None)
    assert paper.engine.unprotected() == []  # nothing rests on an exchange in paper mode

    sent = []

    class Stopped:
        store = live_rig.store
        unprotected = live_rig.engine.unprotected

        def run(self):
            raise KeyboardInterrupt

    monkeypatch.setattr(live_rig.store, "close", lambda: None)
    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    monkeypatch.setattr(cli, "keep_running", lambda: None)
    monkeypatch.setattr(cli, "start", lambda _cfg, _telegram: Stopped())
    monkeypatch.setattr(Telegram, "send", lambda _self, text: sent.append(text))
    before = cli.signal.getsignal(cli.signal.SIGINT)
    cli.cmd_run(live_rig.cfg, None)
    assert len(sent) == 1 and sent[0].startswith("Bot stopped by you\nACTION NEEDED: BTC/USD may")
    assert cli.signal.getsignal(cli.signal.SIGINT) is before  # Ctrl+C is as it was


def test_a_second_copy_is_refused_and_update_waits_for_the_bot_to_stop(capsys):
    lock = cli.single_instance()
    with pytest.raises(cli.AlreadyRunning):
        cli.single_instance()
    with pytest.raises(SystemExit) as stop:
        cli.cmd_stopped(None, None)
    assert stop.value.code == 3 and "The bot is running" in capsys.readouterr().out
    lock.close()
    cli.cmd_stopped(None, None)  # nothing running now: no complaint


def test_bad_settings_end_the_bot_instead_of_restarting_it(cfg, monkeypatch):
    def refuse(_cfg, _telegram):
        raise config.ConfigError("symbols is empty")

    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    monkeypatch.setattr(cli, "keep_running", lambda: None)
    monkeypatch.setattr(cli, "start", refuse)
    with pytest.raises(config.ConfigError):
        cli.cmd_run(cfg, None)
    cli.single_instance().close()


def test_a_stop_for_bad_settings_is_told_on_telegram_even_if_the_internet_comes_late(
    monkeypatch, capsys
):
    def refuse():
        raise config.ConfigError("symbols is empty")

    answers = [requests.ConnectionError("offline"), requests.ConnectionError("offline"), {"ok": True}]
    sent, waits = [], []

    def call(_self, _method, **params):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        sent.append(params["text"])
        return answer

    clock = [0.0]

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(cli.sys, "argv", ["bot", "run"])
    monkeypatch.setattr(config, "load", refuse)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setattr(Telegram, "call", call)
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    with pytest.raises(SystemExit) as stop:
        cli.main()
    assert stop.value.code == 2 and waits == [30, 30]
    assert sent == ["Bot stopped and will not restart by itself: symbols is empty"]
    assert "Error: symbols is empty" in capsys.readouterr().out


def test_an_env_file_saved_in_the_wrong_encoding_is_explained(tmp_path, monkeypatch):
    import dotenv

    (tmp_path / ".env").write_text("TELEGRAM_BOT_TOKEN=abc\n", encoding="utf-16")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "load_dotenv", dotenv.load_dotenv)
    with pytest.raises(config.ConfigError, match="Could not read .env"):
        config.load()


def test_the_bot_starts_even_if_the_log_file_cannot_be_written(tmp_path, monkeypatch, capsys):
    (tmp_path / "logs").write_text("a file where the folder should be")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    seen = {}
    monkeypatch.setattr(cli.logging, "basicConfig", lambda **kwargs: seen.update(kwargs))
    cli.setup_logging()
    assert len(seen["handlers"]) == 1
    assert "Cannot write logs/bot.log" in capsys.readouterr().out


def test_a_position_cannot_be_closed_twice(cfg):
    store = Store(":memory:", cfg.capital)
    pos = store.open_position(SYM, Fill(2.0, 200.0, 0.8), 95.0)
    store.close_position(pos, Fill(2.0, 220.0, 0.9), "trend ended")
    cash = store.number("cash")
    with pytest.raises(LookupError):
        store.close_position(pos, Fill(2.0, 220.0, 0.9), "resolved by hand")
    assert store.number("cash") == cash and store.trade_stats()[0] == 1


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


def test_ledger_refuses_another_exchange_or_currency(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    cli.open_store(cfg).db.close()
    cli.open_store(cfg).db.close()
    for other in (
        dataclasses.replace(cfg, exchange="binance"),
        dataclasses.replace(cfg, symbols=["BTC/EUR"]),
    ):
        with pytest.raises(config.ConfigError, match="rename data/paper.db"):
            cli.open_store(other)
    cli.open_store(dataclasses.replace(cfg, symbols=["ETH/USD"])).db.close()


def test_your_config_overrides_the_defaults_and_may_leave_things_out(tmp_path, defaults):
    path = tmp_path / "config.toml"
    path.write_text('capital = 250\nsymbols = ["SOL/USD"]\n[risk]\nmax_drawdown = 0.1\n')
    mine = config.load(path)
    assert (mine.capital, mine.symbols, mine.risk.max_drawdown) == (250, ["SOL/USD"], 0.1)
    assert mine.risk.risk_per_trade == defaults.risk.risk_per_trade
    assert mine.strategy == defaults.strategy and mine.mode == "paper"


def test_broken_config_gives_a_plain_message(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("this is not toml")
    with pytest.raises(config.ConfigError, match="Could not read config.toml"):
        config.load(path)


def test_config_saved_by_notepad_with_a_byte_order_mark(tmp_path):
    path = tmp_path / "config.toml"
    path.write_bytes(b"\xef\xbb\xbf" + DEFAULTS.read_bytes().replace(b"1000.0", b"777"))
    assert config.load(path).capital == 777


@pytest.mark.parametrize("old,new,message", [
    ("capital = 1000.0", 'capital = "1000"', "capital must be a number"),
    ("capital = 1000.0", "capital = true", "capital must be a number"),
    ('symbols = ["BTC/USD", "ETH/USD"]', 'symbols = "BTC/USD"', "symbols must be a list"),
    ("poll_seconds = 60", "poll_seconds = 60.5", "poll_seconds must be a whole number"),
    ("fast_ema = 20", "fast_ema = 20.0", "fast_ema must be a whole number"),
    ("rsi_max = 75", 'rsi_max = "75"', "rsi_max must be a number"),
    ("risk_per_trade = 0.01", 'risk_per_trade = "1%"', "risk_per_trade must be a number"),
    ('mode = "paper"', "mode = 1", "mode must be text"),
    ("fee = 0.004", "fee = 0.4", "fee must be a fraction"),
    ("rsi_max = 75", "rsi_max = 101", "rsi_max must be between 0 and 100"),
    ("fee = 0.004", "feee = 0.004", "Could not read"),
])
def test_wrong_values_in_config_are_reported(old, new, message, tmp_path):
    text = DEFAULTS.read_text()
    assert text.count(old) == 1
    path = tmp_path / "config.toml"
    path.write_text(text.replace(old, new))
    with pytest.raises(config.ConfigError, match=message):
        config.load(path)


def test_whole_numbers_are_fine_where_fractions_are_expected(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(DEFAULTS.read_text().replace("capital = 1000.0", "capital = 250"))
    assert config.load(path).capital == 250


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
    telegram.flush()
    assert len(telegram.outbox) == 1 and "SECRET" not in caplog.text

    class Ok:
        def json(self):
            return {"ok": True}

    monkeypatch.setattr(requests, "post", lambda url, **_: Ok())
    telegram.retry_at = 0
    telegram.flush()
    assert not telegram.outbox


def test_telegram_answering_nonsense_is_treated_as_unreachable(monkeypatch):
    telegram = Telegram("TOKEN", "1")
    for nonsense in (["?"], {"ok": False, "parameters": "soon"}, {"parameters": {"retry_after": "x"}}):
        monkeypatch.setattr(
            requests, "post", lambda url, **_k: type("R", (), {"json": lambda _s: nonsense})()
        )
        telegram.retry_at = 0.0
        telegram.send("hello")
        telegram.flush()
        assert telegram.outbox and telegram.retry_at > 0


@pytest.mark.parametrize("fault", [
    {"ok": False, "error_code": 500, "description": "Internal Server Error"},
    {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 7",
     "parameters": {"retry_after": 7}},
])
def test_a_telegram_fault_does_not_cost_a_message(fault, monkeypatch):
    telegram = Telegram("T", "1")
    answers = [fault] * 20 + [{"ok": True}]
    delivered = []

    def call(_method, **params):
        answer = answers.pop(0)
        if answer.get("ok"):
            delivered.append(params["text"])
        return answer

    monkeypatch.setattr(telegram, "call", call)
    telegram.send("ACTION NEEDED: BTC/USD is frozen")
    for _ in range(21):
        telegram.retry_at = 0
        telegram.flush()
    assert delivered == ["ACTION NEEDED: BTC/USD is frozen"] and not telegram.outbox


def test_forget_also_covers_keys_below_it():
    telegram = Telegram()
    telegram.sent_at = {"error:BTC/USD:KeyError": 1.0, "error:BTC/USDT:KeyError": 1.0, "frozen": 1.0}
    telegram.forget("error:BTC/USD")
    assert sorted(telegram.sent_at) == ["error:BTC/USDT:KeyError", "frozen"]


def test_telegram_never_blocks_trading_and_skips_a_message_it_keeps_refusing(monkeypatch):
    telegram = Telegram("T", "1")
    posts = []

    class Refused:
        def json(self):
            return {"ok": False, "description": "Bad Request: chat not found"}

    def post(url, **_):
        posts.append(url)
        return Refused()

    monkeypatch.setattr(requests, "post", post)
    telegram.send("first")
    assert not posts  # sending only queues: delivery happens after trading, in flush()
    telegram.send("second")
    from bot import telegram as telegram_module

    for _ in range(telegram_module.MAX_REFUSALS):
        telegram.retry_at = 0
        telegram.flush()
    assert [m for m in telegram.outbox] == ["second"]

    telegram.send_once("k", "x")
    telegram.send_once("k", "x")
    assert len(telegram.outbox) == 2
    telegram.forget("k")
    telegram.send_once("k", "x")
    assert len(telegram.outbox) == 3


def test_candles_skip_gaps_in_history(cfg):
    history = [c for c in walk(2000) if not 400 <= c[0] // STEP < 900]  # a long outage

    class Paged:
        def fetch_ohlcv(self, _s, _tf, since, limit):
            return [c for c in history if since <= c[0] < since + 150 * STEP]

    got = Market(Paged(), cfg).candles(SYM, 1900, now_ms=1999 * STEP + 5)
    assert got[0][0] == 99 * STEP and got[-1][0] == 1998 * STEP and len(got) == 1400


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


def test_no_buys_while_a_coin_the_bot_holds_has_no_price(rig, monkeypatch):
    rig.store.open_position("OLD/USD", Fill(1.0, 100.0, 0.4), 90.0)  # its pair was delisted

    def ticker(symbol):
        if symbol == "OLD/USD":
            raise ccxt.BadSymbol("gone")
        return {"last": 100.0}

    clock = [0.0]
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: clock[0])
    rig.client.fetch_ticker = ticker
    rig.tick(enter=True)
    assert rig.pos is None and not any("Skipped" in m for m in rig.messages)  # waits at first
    assert not rig.store.get("day")  # and the limits are left alone meanwhile
    clock[0] += 301
    rig.engine.tick()
    assert rig.pos is None
    assert (
        f"Skipped a {SYM} buy signal: the bot holds OLD/USD and cannot check it right now"
        in rig.messages
    )
    rig.messages.clear()
    rig.engine.tick()
    assert not any("Skipped" in m for m in rig.messages)  # said once per signal


def test_a_buy_waits_a_moment_if_the_limits_cannot_be_checked(rig):
    rig.store.open_position("OLD/USD", Fill(1.0, 100.0, 0.4), 90.0)
    failing = [True]

    def ticker(symbol):
        if symbol == "OLD/USD" and failing[0]:
            raise ccxt.RequestTimeout("slow")
        return {"last": 100.0}

    rig.client.fetch_ticker = ticker
    rig.engine.broker = PaperBroker(rig.cfg)  # OLD/USD needs no real stop order here
    rig.tick(enter=True)
    assert rig.pos is None and not any("Skipped" in m for m in rig.messages)
    failing[0] = False
    rig.engine.tick()  # same candle, one minute later
    assert rig.pos


def test_a_failed_stop_check_after_time_offline_causes_no_false_halt(live):
    """The stop sold at 95 while the PC was off. The price went on to 10."""
    live.tick(enter=True)
    live.messages.clear()
    live.client.fill(live.pos.stop_id, 95.0)
    working = live.client.fetch_order
    live.client.fetch_order = lambda *_a: (_ for _ in ()).throw(ccxt.RequestTimeout("slow"))
    live.tick(price=10.0)
    assert not live.store.get("halted") and not live.store.get("loss_day")
    assert not any("HALTED" in m or "Summary" in m for m in live.messages)
    live.client.fetch_order = working
    live.engine.tick()
    assert live.pos is None and not live.store.get("halted")
    assert live.engine.equity() == pytest.approx(1000 - 2 * 5 - 200 * 0.004 - 190 * 0.004)


def test_backtest_stops_buying_at_the_drawdown_limit_and_says_so(cfg):
    risky = dataclasses.replace(
        cfg, risk=config.RiskConfig(risk_per_trade=0.05, max_position=1.0, daily_loss_limit=0.9,
                                    max_drawdown=0.05)
    )
    candles = walk(6000, seed=5, drift=-0.0004)
    halted = backtest.run(candles, risky)
    free = backtest.run(candles, dataclasses.replace(
        risky, risk=dataclasses.replace(risky.risk, max_drawdown=0.99)))
    assert halted.halted_at and len(halted.trades) < len(free.trades)
    assert "The drawdown limit was reached on" in backtest.report(SYM, candles, risky)
    assert "drawdown limit" not in backtest.report(SYM, walk(1500), cfg)


def test_binance_pair_without_stop_loss_orders_is_refused_before_trading(cfg):
    live_cfg = dataclasses.replace(cfg, mode="live", exchange="binance")
    client = FakeClient()
    client.id = "binance"
    client.markets[SYM]["info"] = {"orderTypes": ["LIMIT", "MARKET", "STOP_LOSS_LIMIT"]}
    with pytest.raises(config.ConfigError, match="does not allow stop-loss market orders"):
        Market(client, live_cfg).check_symbols()
    Market(client, cfg).check_symbols()  # paper trading does not need them
    client.markets[SYM]["info"]["orderTypes"].append("STOP_LOSS")
    Market(client, live_cfg).check_symbols()


def test_unknown_exchange_name_is_a_settings_error(cfg):
    with pytest.raises(config.ConfigError, match="small letters"):
        exchange_module.connect(dataclasses.replace(cfg, exchange="Kraken"))


def test_backtest_on_random_prices_finds_no_edge(cfg):
    """A profit on pure noise would mean the backtest is cheating."""
    free = dataclasses.replace(cfg, costs=config.Costs(fee=0.0, slippage=0.0))
    returns = [backtest.run(walk(3000, seed=s, drift=-0.015**2 / 2), free).final / 1000 - 1
               for s in range(60)]
    mean = sum(returns) / len(returns)
    spread = (sum((r - mean) ** 2 for r in returns) / len(returns)) ** 0.5
    assert abs(mean) < 3 * spread / len(returns) ** 0.5
