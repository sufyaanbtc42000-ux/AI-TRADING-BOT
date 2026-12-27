"""One small rule of the bot per test. They were written by changing the code one line
at a time and adding a test wherever the other tests did not notice the change.
"""

import dataclasses
import math
import os
import sqlite3
import threading
import time

import ccxt
import pytest
import requests

from bot import __main__ as cli
from bot import backtest, config, engine as engine_module, exchange as exchange_module
from bot import telegram as telegram_module
from bot.engine import Engine
from bot.exchange import KrakenNonce, LiveBroker, Market, PaperBroker, Rejected, Unknown
from bot.store import Fill, Store
from bot.strategy import Signal, atr, ema, position_size, rsi, signals
from bot.telegram import Telegram
from test_bot import STEP, SYM, FakeClient, Rig, Site, kraken_site, offline, resolve, run_check


@pytest.fixture
def cfg(defaults):
    return dataclasses.replace(defaults, symbols=[SYM])


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(exchange_module.time, "sleep", lambda _s: None)
    monkeypatch.setattr(engine_module.time, "sleep", lambda _s: None)


@pytest.fixture
def live(cfg, monkeypatch):
    return Rig(cfg, True, monkeypatch)


@pytest.fixture
def paper(cfg, monkeypatch):
    return Rig(cfg, False, monkeypatch)


def market_orders(rig, side):
    return [s for s in rig.client.sent if s[0] == side and not s[2]]


def stop_orders(rig):
    return [s for s in rig.client.sent if s[2]]


# exchange.py: _await_fill ------------------------------------------------


def test_an_order_that_never_finishes_freezes_the_pair_and_is_not_sent_again(live):
    """If "still not finished" counted as a refusal, the buy could fill later unrecorded."""
    live.client.fill = lambda _oid, _price: None  # the exchange keeps the order open
    live.tick(enter=True)
    assert live.pos is None and SYM in live.store.pending()
    assert any("ACTION NEEDED" in m for m in live.messages)
    assert not any("did not go through" in m for m in live.messages)
    live.engine.tick()
    live.tick(enter=True)
    assert len(market_orders(live, "buy")) == 1


def test_a_slow_fill_is_waited_for(live):
    """With only one look at the order, every slow fill would freeze the pair."""
    real, calls = live.client.fetch_order, []

    def lagging(oid, symbol):
        calls.append(oid)
        order = real(oid, symbol)
        return {**order, "status": "open", "filled": 0} if len(calls) <= 4 else order

    live.client.fetch_order = lagging
    live.tick(enter=True)
    assert live.pos and live.pos.stop_id and not live.store.pending()


def test_a_failed_look_at_a_new_order_is_tried_again(live):
    """One network error while reading the new order must not freeze the pair."""
    real, calls = live.client.fetch_order, []

    def flaky(oid, symbol):
        calls.append(oid)
        if len(calls) == 1:
            raise ccxt.NetworkError("blip")
        return real(oid, symbol)

    live.client.fetch_order = flaky
    live.tick(enter=True)
    assert live.pos and not live.store.pending()


@pytest.mark.parametrize("status", ["canceled", "expired", "rejected"])
def test_a_buy_the_exchange_dropped_unfilled_leaves_nothing_behind(live, status):
    """An order that ended with nothing filled is a clean refusal, not a freeze."""
    live.client.fill = lambda oid, _price: live.client.orders[oid].update(status=status)
    live.tick(enter=True)
    assert live.pos is None and not live.store.pending()
    assert live.store.number("cash") == 1000
    assert any("did not go through" in m for m in live.messages)
    assert not any("ACTION NEEDED" in m for m in live.messages)


def test_a_finished_buy_that_shows_no_fill_freezes_the_pair(live):
    """'closed' with nothing filled yet is unclear, and must not be called a refusal."""
    live.client.fill = lambda oid, _price: live.client.orders[oid].update(status="closed")
    live.tick(enter=True)
    assert live.pos is None and SYM in live.store.pending()
    assert not any("did not go through" in m for m in live.messages)


def test_a_finished_order_without_a_price_is_not_booked_at_zero(live):
    """Filled but no cost and no average price yet."""
    live.client.fill = lambda oid, _price: live.client.orders[oid].update(
        status="closed", filled=live.client.orders[oid]["amount"]
    )
    live.tick(enter=True)
    assert live.pos is None and SYM in live.store.pending()


def test_fill_value_comes_from_the_average_price_if_the_cost_is_missing(live):
    order = {"side": "sell", "filled": 2.0, "average": 50.0, "fee": {"cost": 0.4, "currency": "USD"}}
    assert live.engine.broker._fill(order, SYM) == Fill(2.0, 100.0, 0.4)


@pytest.mark.parametrize("fee,expected", [
    ({"cost": 0.002, "currency": "BTC"}, 0.1),  # taken in coins: valued at the sale price
    ({"cost": 0.3, "currency": "USD"}, 0.3),
    ({"cost": 0.0001, "currency": "BNB"}, 0.4),  # another coin: the fee from the settings
    (None, 0.4),  # not reported at all: the same estimate
])
def test_the_fee_of_a_sale_is_counted_whatever_it_is_paid_in(live, fee, expected):
    order = {"side": "sell", "filled": 2.0, "cost": 100.0, "fee": fee}
    assert live.engine.broker._fill(order, SYM) == Fill(2.0, 100.0, pytest.approx(expected))


def test_a_buy_the_account_cannot_pay_for_is_not_sent(live):
    live.client.balance = 10.0
    live.tick(enter=True)
    assert live.pos is None and not live.client.sent and not live.store.pending()
    assert any("account has 10.00 free" in m for m in live.messages)


@pytest.mark.parametrize("balance,bought", [(200.5, False), (201.0, True)])
def test_the_account_must_cover_the_order_and_its_fee(live, balance, bought):
    live.client.balance = balance  # 2 coins at 100 cost 200, plus 0.80 in fees
    live.tick(enter=True)
    assert bool(live.pos) is bought


def test_the_frozen_note_names_the_order_that_got_no_answer(live):
    """The user has to find that order on the exchange."""
    live.client.fill = lambda _oid, _price: None  # the buy is taken, and never finishes
    live.tick(enter=True)
    assert live.store.pending()[SYM] == "market buy 2, order O1"


def test_the_frozen_note_says_when_it_was_the_stop_loss(live):
    live.client.fail_create = lambda _side, params: ccxt.RequestTimeout("lost") if params else None
    live.tick(enter=True)
    assert live.store.pending()[SYM] == "stop-loss 2"
    assert any("stop-loss sent but got no clear answer" in m for m in live.messages)


def test_a_fee_in_coins_comes_off_the_coins_bought_even_if_the_reply_names_no_side(live):
    def fetch(oid, _symbol):
        order = dict(live.client.orders[oid], fee={"cost": 0.002, "currency": "BTC"})
        del order["side"]
        return order

    live.client.fetch_order = fetch
    live.tick(enter=True)
    assert live.pos.qty == pytest.approx(1.998)


def test_fee_taken_in_coins_is_read_from_the_reply_to_the_order(live):
    """Binance names the fee only in the reply to the order, not when it is read later."""
    real = live.client.create_order

    def create(symbol, type_, side, qty, price=None, params=None):
        reply = real(symbol, type_, side, qty, price, params)
        if side == "buy":
            del live.client.orders[reply["id"]]["fee"]
            reply["fees"] = [{"cost": qty * 0.001, "currency": "BTC"}]
        return reply

    live.client.create_order = create
    live.tick(enter=True)
    bought = market_orders(live, "buy")[0][1]
    assert live.pos.qty == pytest.approx(bought * 0.999)
    assert stop_orders(live)[0][1] <= live.pos.qty  # the stop never asks for more than is held


def test_a_reply_without_an_order_id_freezes_the_pair(live):
    """Without an id the bot cannot follow the stop order, and would place a second one."""
    real = live.client.create_order

    def create(symbol, type_, side, qty, price=None, params=None):
        reply = real(symbol, type_, side, qty, price, params)
        return {"id": None, "status": None} if params else reply

    live.client.create_order = create
    live.tick(enter=True)
    assert live.pos and SYM in live.store.pending()
    live.engine.tick()
    assert len(stop_orders(live)) == 1


# exchange.py: sell and check_stop -----------------------------------------


def test_no_market_sell_while_the_stop_order_is_still_open(live):
    """Selling with the stop still resting would sell the coins twice."""

    def refuse(_oid, _symbol):
        raise ccxt.ExchangeError("the exchange did not cancel it")

    live.tick(enter=True)
    live.client.cancel_order = refuse
    live.tick(exit=True)
    assert live.pos and live.client.orders[live.pos.stop_id]["status"] == "open"
    assert market_orders(live, "sell") == []
    assert any("not cancelled yet" in m for m in live.messages)


def test_a_network_fault_while_cancelling_the_stop_is_simply_tried_again(live):
    live.tick(enter=True)
    cancel = live.client.cancel_order

    def offline(_oid, _symbol):
        raise ccxt.NetworkError("offline")

    live.client.cancel_order = offline
    live.messages.clear()
    live.tick(exit=True)
    assert live.pos and live.pos.stop_id and not live.store.pending()
    # One bad minute is no reason for an alarm.
    assert not any(m.startswith(("Error", "ACTION")) for m in live.messages)
    live.client.cancel_order = cancel
    live.engine.tick()
    assert live.pos is None and len(market_orders(live, "sell")) == 1


def test_a_position_whose_stop_was_cancelled_for_a_sale_counts_as_unprotected(live):
    live.tick(enter=True)
    busy = lambda side, params: ccxt.OnMaintenance("busy") if side == "sell" and not params else None
    live.client.fail_create = busy
    live.tick(exit=True)
    assert live.pos and live.pos.stop_id is None  # the stop is gone and the sale did not happen
    assert live.engine.unprotected() == [SYM]
    live.client.fail_create = None
    live.engine.tick()
    assert live.pos is None


def test_a_stop_that_is_gone_is_forgotten_even_if_no_new_one_can_be_placed(live):
    live.tick(enter=True)
    live.client.orders[live.pos.stop_id]["status"] = "canceled"
    live.client.fail_create = lambda _side, _params: ccxt.DDoSProtection("slow down")
    live.engine.tick()
    assert live.pos and live.pos.stop_id is None
    assert live.engine.unprotected() == [SYM]


def test_orders_are_sent_in_amounts_the_exchange_accepts(live):
    pos = live.store.open_position(SYM, Fill(1.23456789, 123.456789, 0.0), 95.0)
    broker = live.engine.broker
    broker.place_stop(pos)
    assert live.client.sent[-1][:2] == ("sell", 1.234567)
    live.store.clear_pending(SYM)
    broker.sell(pos, 100.0)
    assert live.client.sent[-1][:2] == ("sell", 1.234567)


def test_a_sale_the_exchange_refuses_freezes_the_pair(live):
    live.tick(enter=True)
    refuse = lambda side, params: ccxt.InsufficientFunds("no coins") if side == "sell" and not params else None
    live.client.fail_create = refuse
    live.tick(exit=True)
    assert live.pos and "sell was rejected" in live.store.pending()[SYM]
    assert any(m.startswith("ACTION NEEDED") and "sell was rejected" in m for m in live.messages)
    sent = len(live.client.sent)
    live.tick(exit=True)
    assert len(live.client.sent) == sent  # left alone until the user has looked


@pytest.mark.parametrize("status", ["expired", "rejected"])
def test_a_stop_the_exchange_dropped_is_replaced(live, status):
    """An expired stop would be taken for a working one for ever."""
    live.tick(enter=True)
    old = live.pos.stop_id
    live.client.orders[old]["status"] = status
    live.engine.tick()
    assert live.pos.stop_id != old
    assert live.client.orders[live.pos.stop_id]["status"] == "open"


def test_a_stop_cancelled_after_a_partial_fill_freezes_the_pair(live):
    """Part of the coins are sold; a new stop for all of them would be wrong."""
    live.tick(enter=True)
    stop = live.client.orders[live.pos.stop_id]
    stop.update(status="canceled", filled=stop["amount"] / 2, average=95.0, cost=stop["amount"] / 2 * 95)
    sent = len(live.client.sent)
    live.engine.tick()
    live.engine.tick()
    assert live.pos and "partial fill" in live.store.pending()[SYM]
    assert any("ACTION NEEDED" in m for m in live.messages)
    assert len(live.client.sent) == sent


def test_a_filled_stop_without_fill_details_freezes_the_pair(live):
    """The alert says "frozen", so the pair must really be frozen for "resolve" to work."""
    live.tick(enter=True)
    live.client.orders[live.pos.stop_id].update(status="closed")
    live.engine.tick()
    assert live.pos and SYM in live.store.pending()


# exchange.py: market data --------------------------------------------------


def test_amounts_are_rounded_down_to_the_step_and_keep_a_margin_over_the_minimum(cfg):
    market = Market(FakeClient(), cfg)  # six decimals, at least 1 USD per order
    assert market.round_qty(SYM, 1.23456789, 100.0) == 1.234567
    assert market.round_qty(SYM, 0.0115, 100.0) == 0  # worth 1.15: too close to the minimum
    assert market.round_qty(SYM, 0.0125, 100.0) == 0.0125


def test_a_pair_that_is_not_a_spot_pair_is_a_settings_error(cfg):
    client = FakeClient()
    client.markets = {SYM: {"spot": False, "swap": True, "active": True}}
    with pytest.raises(config.ConfigError, match="not a spot pair"):
        Market(client, cfg).check_symbols()


def test_an_order_below_the_minimum_amount_is_not_bought(cfg):

    class Tiny:
        def load_markets(self, reload=False):
            pass

        def market(self, _s):
            return {"limits": {"amount": {"min": 0.001}, "cost": {"min": None}}}

        def amount_to_precision(self, _s, qty):
            return f"{math.floor(qty * 1e5 + 1e-9) / 1e5:.5f}"

    market = Market(Tiny(), cfg)
    assert market.round_qty(SYM, 0.0009, 100_000) == 0
    assert market.round_qty(SYM, 0.002, 100_000) == 0.002


@pytest.mark.parametrize("last", [0, 0.0, None])
def test_a_ticker_without_a_price_is_not_traded_on(paper, last):
    """A price of zero would sell at the paper stop and halt the bot for a false drawdown."""
    paper.tick(enter=True)
    paper.client.last = last
    paper.engine.tick()
    assert paper.pos and not paper.store.get("halted")
    assert not any("HALTED" in m or "SELL" in m for m in paper.messages)


def test_a_pair_the_exchange_does_not_have_is_a_settings_error(cfg):
    """Otherwise the bot would retry for ever instead of saying what is wrong."""
    other = dataclasses.replace(cfg, symbols=["DOGE/USD"])
    with pytest.raises(config.ConfigError, match="DOGE/USD is not a spot pair"):
        Market(FakeClient(), other).check_symbols()


def test_refresh_reads_the_rules_anew_from_the_exchange(cfg):
    asked = []
    client = FakeClient()
    client.load_markets = lambda reload=False: asked.append(reload)
    Market(client, cfg).refresh()
    assert asked == [True]


def test_a_paper_price_exactly_at_the_stop_sells(paper):
    paper.tick(enter=True)
    paper.tick(price=paper.pos.stop)
    assert paper.pos is None and any("stop-loss hit" in m for m in paper.messages)


def test_the_api_keys_go_only_to_the_exchange_the_bot_trades_on(cfg, monkeypatch):
    monkeypatch.setenv("EXCHANGE_API_KEY", " k \n")
    monkeypatch.setenv("EXCHANGE_API_SECRET", "s")
    live_cfg = dataclasses.replace(cfg, mode="live")
    trading = exchange_module.connect(live_cfg)
    assert (trading.apiKey, trading.secret) == ("k", "s")
    assert not exchange_module.connect(live_cfg, "bitstamp").apiKey  # history for a backtest
    assert not exchange_module.connect(cfg).apiKey  # paper mode
    # No request may hang for ever, and the exchange's rate limits are kept.
    assert trading.timeout == 20000 and trading.enableRateLimit


def test_a_backtest_never_uses_the_api_keys(cfg, monkeypatch):
    made = []

    def connect(settings, name=None):
        made.append((settings.mode, name))
        raise ccxt.NetworkError("far enough")

    monkeypatch.setattr(cli, "connect", connect)
    args = type("Args", (), {"exchange": None, "days": 30, "symbols": None})
    with pytest.raises(ccxt.NetworkError):
        cli.cmd_backtest(dataclasses.replace(cfg, mode="live"), args)
    assert made == [("paper", None)]


def test_paper_fills_include_slippage_and_fees(cfg):
    """Paper results must not look better than live ones."""
    broker = PaperBroker(dataclasses.replace(cfg, costs=config.Costs(fee=0.01, slippage=0.02)))
    bought = broker.buy(SYM, 2.0, 100.0)
    assert (bought.gross, bought.fee) == (pytest.approx(204.0), pytest.approx(2.04))
    pos = Store(":memory:", 1000).open_position(SYM, bought, 90.0)
    sold = broker.sell(pos, 100.0)
    assert (sold.gross, sold.fee) == (pytest.approx(196.0), pytest.approx(1.96))


# engine.py -----------------------------------------------------------------


def test_a_rejected_buy_is_not_sent_again_on_the_same_signal(live):
    """A refusal uses the signal up; it must not be repeated every minute."""
    live.client.fail_create = lambda _side, _p: ccxt.InsufficientFunds("no")
    live.tick(enter=True)
    live.engine.tick()
    live.engine.tick()
    assert len(live.client.sent) == 1
    assert len([m for m in live.messages if "did not go through" in m]) == 1
    assert not any(m.startswith("Error") for m in live.messages)


def test_a_sale_forced_by_a_refused_stop_is_not_followed_by_a_second_buy(live):
    """The stop is refused, the first try to sell meets a busy exchange."""

    def fail(side, params):
        if params:
            return ccxt.InvalidOrder("would trigger immediately")
        if side == "sell" and not market_orders(live, "sell")[1:]:
            return ccxt.DDoSProtection("slow down")
        return None

    live.client.fail_create = fail
    live.tick(enter=True)
    assert live.pos and not live.pos.stop_id  # bought, no stop, the sale did not go out
    live.engine.tick()  # same candle
    live.engine.tick()
    assert live.pos is None and len(market_orders(live, "buy")) == 1


def test_no_buy_while_the_risk_limits_cannot_be_checked(rig_with_clock):
    """An error in the limits must stop buying, not allow it."""
    rig, clock = rig_with_clock

    def broken(_equity):
        raise RuntimeError("disk I/O error")

    rig.store.raise_peak = broken
    rig.tick(enter=True)
    assert rig.pos is None
    clock[0] += 301
    rig.engine.tick()
    assert rig.pos is None
    assert any("the risk limits could not be checked" in m for m in rig.messages)


@pytest.fixture
def rig_with_clock(cfg, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: clock[0])
    return Rig(cfg, False, monkeypatch), clock


def test_a_buy_whose_answer_was_lost_has_used_up_its_signal(live):
    live.client.fail_create = lambda _side, _params: ccxt.RequestTimeout("lost")
    live.tick(enter=True)
    assert SYM in live.store.pending()
    assert live.store.get(f"candle:{SYM}") == str(Engine.last_closed(live.cfg))


def test_candles_are_asked_for_once_per_candle_not_every_minute(paper):
    asked = []
    candles = paper.market.candles
    paper.market.candles = lambda *a: asked.append(1) or candles(*a)
    paper.tick()
    paper.engine.tick()
    paper.engine.tick()
    assert len(asked) == 1
    paper.tick()
    assert len(asked) == 2


def test_an_order_must_also_be_large_enough_at_its_stop_price(cfg, monkeypatch):
    # 0.0125 coins are worth 1.25 at the price, which the exchange takes, but 1.19 at the stop.
    paper = Rig(dataclasses.replace(cfg, capital=6.25), False, monkeypatch)
    paper.tick(enter=True)
    assert paper.pos is None
    assert any("below the minimum order size" in m for m in paper.messages)


def test_a_frozen_pair_does_not_keep_the_other_pairs_from_trading(cfg, monkeypatch):
    two = Rig(dataclasses.replace(cfg, symbols=[SYM, "ETH/USD"]), True, monkeypatch)
    two.store.open_position(SYM, Fill(1.0, 100.0, 0.4), 95.0)
    two.store.set_pending(SYM, "market sell 1")
    two.tick(enter=True)
    assert "ETH/USD" in two.store.positions()


def test_no_limits_are_worked_out_from_a_guessed_price(live):
    """Right after a start, a frozen pair has no price yet if the exchange cannot be reached."""
    live.store.open_position(SYM, Fill(1.0, 100.0, 0.4), 95.0)
    live.store.set_pending(SYM, "market sell 1")
    live.client.last = ccxt.NetworkError("offline")
    live.engine.tick()
    assert live.engine.no_buys == f"the bot holds {SYM} and cannot get its price"
    assert live.store.get("day") == ""  # the day's books are not opened on a guess


def test_a_refused_stop_is_tried_again_after_a_pause(live, monkeypatch):
    """The coins just bought may need a moment before they can be sold."""
    waits = []
    monkeypatch.setattr(engine_module.time, "sleep", waits.append)
    live.client.fail_create = lambda _side, params: ccxt.InvalidOrder("no") if params else None
    live.tick(enter=True)
    assert len(stop_orders(live)) == 3 and waits == [2, 2]


def test_too_little_history_is_reported_and_not_traded(paper):
    """The user must hear why the bot never buys."""
    paper.market.candles = lambda _s, _n, _now=None: [[paper.now - STEP - paper.now % STEP]] * 100
    paper.tick(enter=True)
    assert paper.pos is None
    assert any("only 100 of 600 candles available" in m for m in paper.messages)


def test_a_pair_taken_out_of_the_config_is_not_bought_again(paper):
    """Its stop fills, and the same loop must not open a new trade in it."""
    paper.tick(enter=True)
    paper.engine.cfg = dataclasses.replace(paper.cfg, symbols=["ETH/USD"])
    paper.client.fetch_ticker = lambda s: {"last": 90.0 if s == SYM else 100.0}
    paper.market.candles = lambda s, n, _now=None: (
        [[paper.now - STEP - paper.now % STEP]] * n if s == SYM else []
    )
    paper.tick(enter=True)
    assert paper.pos is None and paper.store.trade_stats()[0] == 1
    assert len([m for m in paper.messages if m.startswith("BUY")]) == 1


def test_an_order_too_small_for_the_exchange_is_skipped_with_a_message(cfg, monkeypatch):
    paper = Rig(dataclasses.replace(cfg, capital=0.5), False, monkeypatch)
    paper.tick(enter=True)
    assert paper.pos is None
    assert any("below the minimum order size" in m for m in paper.messages)
    assert not any(m.startswith("Error") for m in paper.messages)


# engine.py: alerts ---------------------------------------------------------


def test_alerts_are_delivered_while_the_loop_runs(paper, monkeypatch):
    """Without flush() in the loop no alert would ever leave the PC."""
    import requests

    posts = []

    class Ok:
        def json(self):
            return {"ok": True}

    monkeypatch.setattr(requests, "post", lambda _url, **k: posts.append(k["json"]["text"]) or Ok())
    paper.engine.telegram = Telegram("T", "1")
    calls = []

    def tick():
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(paper.engine, "tick", tick)
    with pytest.raises(KeyboardInterrupt):
        paper.engine.run()
    assert len(posts) == 1 and "Bot started" in posts[0]


def test_a_fault_that_comes_back_after_a_good_round_is_reported_again(paper, monkeypatch):
    rounds = []

    def tick():
        rounds.append(1)
        if len(rounds) in (1, 2, 4):
            raise RuntimeError("disk I/O error")
        if len(rounds) == 5:
            raise KeyboardInterrupt

    monkeypatch.setattr(paper.engine, "tick", tick)
    with pytest.raises(KeyboardInterrupt):
        paper.engine.run()
    # Rounds 1 and 2 make one message, round 3 is fine, round 4 makes the second.
    assert len([m for m in paper.messages if m.startswith("Error, Main loop")]) == 2


def test_a_risk_limit_fault_that_comes_back_is_reported_again(paper):
    real = paper.store.raise_peak

    def broken(_equity):
        raise RuntimeError("disk I/O error")

    for peak in (broken, broken, real, broken):
        paper.store.raise_peak = peak
        paper.engine.tick()
    assert len([m for m in paper.messages if m.startswith("Error, Risk limits")]) == 2


def test_a_candle_that_is_late_again_is_reported_again(paper):
    on_time = paper.market.candles
    nothing = lambda _s, _n, _now=None: []
    paper.now += 16 * 60_000  # sixteen minutes into a candle
    for candles in (nothing, nothing, on_time):
        paper.market.candles = candles
        paper.engine.tick()
    paper.now += STEP
    paper.market.candles = nothing
    paper.engine.tick()
    assert len([m for m in paper.messages if "has sent no new 4h candle" in m]) == 2


def test_an_outage_alert_in_paper_mode_says_nothing_about_orders_on_the_exchange(rig_with_clock):
    rig, clock = rig_with_clock
    rig.tick(enter=True)
    rig.messages.clear()
    rig.client.last = ccxt.ExchangeNotAvailable("maintenance")
    for _ in range(7):
        clock[0] += 60
        rig.engine.tick()
    assert len(rig.messages) == 1 and "has not been working" in rig.messages[0]
    assert "stop-loss" not in rig.messages[0]


def test_a_clock_that_goes_wrong_a_second_time_is_reported_again(rig_with_clock, monkeypatch):
    rig, clock = rig_with_clock
    monkeypatch.setattr(Engine, "clock_ms", 0)  # put back after the test
    for error in (3_600_000, 3_600_000, 0, 3_600_000):  # an hour slow, set right, slow again
        rig.market.clock_error = lambda error=error: error
        rig.engine.tick()
        clock[0] += 3600
    assert len([m for m in rig.messages if "clock is 60 minutes slow" in m]) == 2


def test_a_frozen_pair_counts_as_unprotected_even_with_nothing_in_the_ledger(live):
    live.client.fail_create = lambda _side, _params: ccxt.RequestTimeout("lost")
    live.tick(enter=True)  # the buy may have gone through all the same
    assert live.pos is None and live.engine.unprotected() == [SYM]


def _press_ctrl_c():
    cli.signal.getsignal(cli.signal.SIGINT)(cli.signal.SIGINT, None)


def _run_until_stopped(monkeypatch, rig):
    """The real cmd_run around the rig's bot. Returns its last words on Telegram."""
    sent = []
    monkeypatch.setattr(rig.store, "close", lambda: None)
    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    monkeypatch.setattr(cli, "keep_running", lambda: None)
    monkeypatch.setattr(cli, "start", lambda _cfg, _telegram: rig.engine)
    monkeypatch.setattr(Telegram, "send", lambda _self, text: sent.append(text))
    before = cli.signal.getsignal(cli.signal.SIGINT)
    try:
        cli.cmd_run(rig.cfg, None)
    except KeyboardInterrupt:
        pytest.fail("Ctrl+C ended the bot with an error")
    assert cli.signal.getsignal(cli.signal.SIGINT) is before
    return sent


def test_ctrl_c_between_two_rounds_stops_at_once(paper, monkeypatch):
    rounds = []
    monkeypatch.setattr(paper.engine, "tick", lambda: rounds.append(1))
    # Pressed while the bot waits for the next minute.
    monkeypatch.setattr(engine_module.time, "sleep", lambda _s: _press_ctrl_c())
    assert _run_until_stopped(monkeypatch, paper) == ["Bot stopped by you"] and rounds == [1]


def test_ctrl_c_pressed_again_during_the_goodbye_changes_nothing(paper, monkeypatch):
    """It must not end the bot with an error: start.bat would start it again."""
    stopping, delivered = [], []

    def sleep(_seconds):
        stopping.append(1)
        _press_ctrl_c()

    def flush(_self):
        if stopping:  # the goodbye is on its way to Telegram, and the user is impatient
            _press_ctrl_c()
            _press_ctrl_c()
            delivered.append(1)

    monkeypatch.setattr(paper.engine, "tick", lambda: None)
    monkeypatch.setattr(engine_module.time, "sleep", sleep)
    monkeypatch.setattr(Telegram, "flush", flush)
    assert _run_until_stopped(monkeypatch, paper) == ["Bot stopped by you"] and delivered == [1]


def test_a_stop_forced_in_the_middle_of_a_sale_says_the_coin_may_have_no_stop_loss(
    live, monkeypatch
):
    live.tick(enter=True)
    stop_id, fetch = live.pos.stop_id, live.client.fetch_order

    def fetch_order(order_id, symbol):
        # The stop-loss has just been cancelled for the sale. Ctrl+C, and later once more.
        if live.client.orders[order_id]["status"] == "canceled":
            _press_ctrl_c()
            live.engine.stop_asked -= 5
            _press_ctrl_c()
        return fetch(order_id, symbol)

    live.client.fetch_order = fetch_order
    live.now += STEP
    live.signal = Signal(False, True, 2.0)  # the trend ended: sell
    sent = _run_until_stopped(monkeypatch, live)
    assert len(sent) == 1 and "ACTION NEEDED: BTC/USD may have no stop-loss" in sent[0]
    assert live.client.orders[stop_id]["status"] == "canceled" and not market_orders(live, "sell")
    assert not live.engine.working


def test_a_sale_that_failed_half_way_counts_as_unprotected_until_it_is_sorted_out(live):
    live.tick(enter=True)
    fetch = live.client.fetch_order

    def fetch_order(order_id, symbol):
        if live.client.orders[order_id]["status"] == "canceled":
            raise ccxt.NetworkError("offline")
        return fetch(order_id, symbol)

    live.client.fetch_order = fetch_order
    live.tick(exit=True)  # the stop-loss was cancelled, then the internet dropped
    assert live.pos and live.engine.unprotected() == [SYM]
    live.client.fetch_order = fetch
    live.engine.tick()
    assert live.pos is None and live.engine.unprotected() == []
    live.tick(enter=True)  # bought again later, with a new stop-loss
    assert live.pos.stop_id and live.engine.unprotected() == []


def test_ctrl_c_works_without_a_window_to_write_to(live, monkeypatch):
    def gone(*_a):
        raise OSError("the window is closed")

    monkeypatch.setattr(engine_module.os, "write", gone)
    live.engine.working = True
    assert live.engine.ctrl_c() and live.engine.stop_asked is not None


def test_a_round_that_ends_in_a_crash_is_over(paper, monkeypatch):
    """Or Ctrl+C would wait for a round that never ends."""

    def failed(*_a):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(paper.engine, "tick", lambda: 1 / 0)
    monkeypatch.setattr(paper.engine, "_problem", failed)
    with pytest.raises(sqlite3.OperationalError):
        paper.engine.run()
    assert not paper.engine.working


def test_ctrl_c_is_an_ordinary_way_to_end_any_command(monkeypatch):
    """start.bat starts the bot again after any ending that it does not know."""

    def interrupted(_cfg, _args):
        raise KeyboardInterrupt

    monkeypatch.setattr(config, "load", lambda: None)
    monkeypatch.setattr(cli, "cmd_status", interrupted)
    monkeypatch.setattr(cli.sys, "argv", ["bot", "status"])
    cli.main()  # no error, so the exit code is 0


def test_start_bat_knows_every_wanted_ending():
    """After any other exit code it starts the bot again."""
    lines = (config.ROOT / "start.bat").read_text().splitlines()
    run = lines.index(r".venv\Scripts\python.exe -m bot run")
    again = next(i for i, line in enumerate(lines) if line.startswith("echo Bot exited"))
    assert [line for line in lines[run + 1 : again] if not line.startswith("rem ")] == [
        "if %errorlevel% equ 0 goto stopped",
        f"if %errorlevel% equ {cli.EXIT_CONFIG} goto stopped",
        # What Windows reports for a program that Ctrl+C or Ctrl+Break ended.
        f"if %errorlevel% equ {0xC000013A - 2**32} goto stopped",
    ]


def test_the_halt_is_announced_once(paper):
    """One HALTED message, not one a minute."""
    paper.engine.tick()
    paper.store.set(cash="800.0")
    paper.now += 86_400_000
    for _ in range(4):
        paper.engine.tick()
    assert len([m for m in paper.messages if m.startswith("HALTED")]) == 1


def test_the_frozen_alert_is_not_repeated_every_minute(live):
    live.client.fail_create = lambda _side, _p: ccxt.RequestTimeout("lost")
    live.tick(enter=True)
    for _ in range(5):
        live.engine.tick()
    assert len([m for m in live.messages if "ACTION NEEDED" in m]) == 1


def test_a_short_outage_is_not_reported_and_a_second_long_one_is(rig_with_clock):
    """Nothing for a blip; each long outage is announced."""
    rig, clock = rig_with_clock
    rig.engine.tick()
    rig.messages.clear()

    def outage(minutes):
        rig.client.last = ccxt.ExchangeNotAvailable("maintenance")
        for _ in range(minutes):
            clock[0] += 60
            rig.engine.tick()
        rig.client.last = 100.0
        clock[0] += 60
        rig.engine.tick()

    outage(3)
    assert rig.messages == []
    outage(7)
    assert len(rig.messages) == 2 and "working again" in rig.messages[1]
    outage(7)  # less than six hours after the first
    assert len(rig.messages) == 4 and "has not been working" in rig.messages[2]


def test_a_nonce_error_makes_the_bot_check_the_clock(live):
    checked = []
    live.tick(enter=True)
    live.market.clock_error = lambda: checked.append(1) or 0
    live.client.fetch_order = lambda *_a: (_ for _ in ()).throw(ccxt.InvalidNonce("nonce"))
    live.engine.tick()
    assert checked


def test_a_buy_never_costs_more_than_the_cash_left(paper):
    """Most of the money is in another coin."""
    paper.store.open_position("OLD/USD", Fill(9.5, 950.0, 0.0), 90.0)
    paper.tick(enter=True)
    assert paper.pos and paper.pos.cost <= 50
    assert paper.store.number("cash") >= 0


# __main__.py ---------------------------------------------------------------


def test_run_takes_the_lock_before_anything_else(cfg, monkeypatch):

    def must_not_start(*_a):
        raise KeyboardInterrupt  # ends cmd_run at once, without the error it should have raised

    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    monkeypatch.setattr(cli, "keep_running", lambda: None)
    monkeypatch.setattr(cli, "start", must_not_start)
    first = cli.single_instance()
    try:
        with pytest.raises(cli.AlreadyRunning):
            cli.cmd_run(cfg, None)
    finally:
        first.close()


class _Stop(Exception):
    pass


def _starting(monkeypatch, check_symbols, builds=None):
    """start() with a fake build(); the third wait ends the test."""
    waits, sent = [], []
    telegram = Telegram()
    telegram.send = sent.append
    engine = type("E", (), {})()
    engine.market = type("M", (), {"check_symbols": staticmethod(check_symbols)})()

    def build(_cfg, _telegram):
        if builds:
            raise builds.pop(0)
        return engine

    def sleep(_s):
        waits.append(1)
        if len(waits) >= 3:
            raise _Stop

    monkeypatch.setattr(cli, "build", build)
    monkeypatch.setattr(cli.time, "sleep", sleep)
    return telegram, sent, engine


def test_a_wrong_pair_stops_the_start_instead_of_retrying(cfg, monkeypatch):

    def check():
        raise config.ConfigError("DOGE/USD is not a spot pair on kraken")

    telegram, _sent, _engine = _starting(monkeypatch, check)
    with pytest.raises(config.ConfigError, match="DOGE"):
        cli.start(cfg, telegram)


def test_a_start_that_fails_is_reported(cfg, monkeypatch):
    """At once for a real fault, after five minutes for a network one."""
    import sqlite3

    telegram, sent, engine = _starting(monkeypatch, lambda: None, [sqlite3.OperationalError("disk full")])
    assert cli.start(cfg, telegram) is engine
    assert len(sent) == 1 and "Bot cannot start, still trying: OperationalError: disk full" in sent[0]

    clock = [0.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    offline = [ccxt.NetworkError("offline"), ccxt.NetworkError("offline")]
    telegram, sent, engine = _starting(monkeypatch, lambda: None, offline)

    def sleep(_s):
        clock[0] += 400

    monkeypatch.setattr(cli.time, "sleep", sleep)
    assert cli.start(cfg, telegram) is engine
    assert len(sent) == 1 and "NetworkError" in sent[0]


def test_a_short_wait_for_the_internet_at_the_start_is_not_reported(cfg, monkeypatch):
    telegram, sent, engine = _starting(monkeypatch, lambda: None, [ccxt.NetworkError("offline")])
    assert cli.start(cfg, telegram) is engine and sent == []


def test_ctrl_c_while_the_bot_is_still_starting_stops_it(cfg, monkeypatch):
    sent, tries = [], []

    def start(_cfg, _telegram):
        tries.append(1)
        if len(tries) > 1:
            raise KeyboardInterrupt  # only reached if the first press went wrong
        cli.signal.getsignal(cli.signal.SIGINT)(cli.signal.SIGINT, None)  # Ctrl+C is pressed

    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    monkeypatch.setattr(cli, "keep_running", lambda: None)
    monkeypatch.setattr(cli, "start", start)
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    monkeypatch.setattr(Telegram, "send", lambda _self, text: sent.append(text))
    monkeypatch.setattr(cli, "open_store", lambda _cfg: Store(":memory:", 1000.0))  # not your own records
    cli.cmd_run(cfg, None)
    assert sent == ["Bot stopped by you"] and len(tries) == 1


def _stopped_while_connecting(rig, monkeypatch):
    """The real cmd_run, start and build. The exchange cannot be reached, and Ctrl+C is
    pressed in the wait before the second try. Returns the bot's last words on Telegram."""
    sent = []

    def unreachable(reload=False):
        raise ccxt.NetworkError("kraken GET https://api.kraken.com/0/public/Assets")

    monkeypatch.setattr(rig.client, "load_markets", unreachable, raising=False)
    monkeypatch.setattr(cli, "connect", lambda _cfg, _name=None: rig.client)
    monkeypatch.setattr(cli, "open_store", lambda _cfg: rig.store)
    monkeypatch.setattr(rig.store, "close", lambda: None)
    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    monkeypatch.setattr(cli, "keep_running", lambda: None)
    monkeypatch.setattr(cli.time, "sleep", lambda _s: _press_ctrl_c())
    monkeypatch.setattr(Telegram, "send", lambda _self, text: sent.append(text))
    cli.cmd_run(rig.cfg, None)
    return sent


def test_stopping_while_still_connecting_names_a_coin_without_a_stop_loss(live, monkeypatch):
    """Such as after a power cut between a buy and its stop-loss, with no internet since."""
    live.store.open_position(SYM, Fill(2.0, 200.0, 0.8), 95.0)
    assert _stopped_while_connecting(live, monkeypatch) == [
        "Bot stopped by you\nACTION NEEDED: BTC/USD may have no stop-loss on the exchange "
        "right now. Start the bot again soon, or check your orders there."
    ]


def test_stopping_while_still_connecting_is_calm_about_a_protected_coin(live, monkeypatch):
    live.tick(enter=True)
    assert live.pos.stop_id
    assert _stopped_while_connecting(live, monkeypatch) == ["Bot stopped by you"]


def test_stopping_while_still_connecting_says_goodbye_even_if_the_ledger_cannot_be_read(
    live, monkeypatch
):
    live.store.open_position(SYM, Fill(2.0, 200.0, 0.8), 95.0)
    monkeypatch.setattr(live.store, "positions", lambda: 1 / 0)
    assert _stopped_while_connecting(live, monkeypatch) == ["Bot stopped by you"]


def _supervised(monkeypatch, runs, clock=None):
    """cmd_run around a pretend bot. Each of `runs` is (seconds it runs, how it ends)."""
    events = []

    class Bot:
        store = type("Ledger", (), {"close": lambda _self: None})()

        def run(self):
            events.append("run")
            seconds, end = runs.pop(0)
            if clock:
                clock[0] += seconds
            raise end

    def send(self, text):
        events.append(f"send {self.prefix}{text.split(':')[0]}")

    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    monkeypatch.setattr(cli, "keep_running", lambda: events.append("keep the PC awake"))
    monkeypatch.setattr(cli, "start", lambda _cfg, _telegram: Bot())
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: events.append(f"wait {seconds}"))
    monkeypatch.setattr(Telegram, "send", send)
    monkeypatch.setattr(Telegram, "flush", lambda _self: events.append("deliver"))
    return events


def test_a_crash_is_told_before_the_wait_to_start_again(cfg, monkeypatch):
    events = _supervised(monkeypatch, [(5, RuntimeError("boom")), (5, KeyboardInterrupt())])
    cli.cmd_run(cfg, None)
    assert events == [
        "keep the PC awake",
        "run",
        "send [PAPER] Bot hit an unexpected error and is starting again",
        "deliver",
        "wait 60",
        "run",
        "send [PAPER] Bot stopped by you",
        "deliver",
    ]


def test_a_crash_after_hours_of_running_is_not_called_a_crash_loop(cfg, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    runs = [(5, RuntimeError("a")), (7200, RuntimeError("b")), (5, KeyboardInterrupt())]
    events = _supervised(monkeypatch, runs, clock)
    cli.cmd_run(cfg, None)
    # The second crash came after two good hours, so it is a first crash again, and
    # that message is not repeated within six hours.
    assert [e for e in events if e.startswith("send")] == [
        "send [PAPER] Bot hit an unexpected error and is starting again",
        "send [PAPER] Bot stopped by you",
    ]
    assert events.count("wait 60") == 2


def test_a_loss_just_over_the_daily_limit_blocks_buying(paper):
    """Just over the 3% limit is enough, not only far over it."""
    paper.engine.tick()
    paper.store.set(cash="969.5")
    paper.tick(enter=True)
    assert paper.pos is None and "daily loss" in paper.messages[-1]


def test_a_new_day_brings_a_summary_and_a_fresh_look_at_the_exchange(paper):
    """Once a day: a summary, the exchange's current rules and a look at the PC clock."""
    refreshed, checked = [], []
    paper.market.refresh = lambda: refreshed.append(1)
    paper.engine.tick()
    paper.market.clock_error = lambda: checked.append(1) or 0
    paper.messages.clear()
    paper.now += 86_400_000
    paper.engine.tick()
    paper.engine.tick()
    assert len([m for m in paper.messages if m.startswith("Summary since")]) == 1
    assert refreshed == [1] and checked == [1]


def test_a_start_alert_is_sent_before_the_bot_is_up(cfg, monkeypatch):
    """Without flush() in start() the alert would wait until the bot has started."""
    import sqlite3

    telegram, sent, engine = _starting(monkeypatch, lambda: None, [sqlite3.OperationalError("disk full")])
    flushed = []
    telegram.flush = lambda: flushed.append(len(sent))
    assert cli.start(cfg, telegram) is engine
    assert flushed == [1]


# telegram.py ---------------------------------------------------------------


def test_a_telegram_call_cannot_hang_the_loop(monkeypatch):
    """Without a timeout one stuck connection would stop trading for good."""
    import requests

    seen = {}

    class Ok:
        def json(self):
            return {"ok": True}

    monkeypatch.setattr(requests, "post", lambda _url, **k: seen.update(k) or Ok())
    telegram = Telegram("T", "1")
    telegram.send("hello")
    telegram.flush()
    assert 0 < seen["timeout"] <= 15


def test_flush_gives_up_after_a_short_while_and_keeps_the_rest(monkeypatch):
    """A slow Telegram must cost the loop seconds, not minutes."""
    import requests
    from bot import telegram as telegram_module

    clock = [0.0]
    monkeypatch.setattr(telegram_module.time, "monotonic", lambda: clock[0])

    class Slow:
        def json(self):
            clock[0] += 8.0  # each message takes eight seconds
            return {"ok": True}

    monkeypatch.setattr(requests, "post", lambda _url, **_k: Slow())
    telegram = Telegram("T", "1")
    for i in range(50):
        telegram.send(f"message {i}")
    telegram.flush()
    assert clock[0] <= telegram_module.FLUSH_SECONDS + 8 and len(telegram.outbox) >= 47


def test_telegram_is_left_alone_for_as_long_as_it_asks(monkeypatch):
    """After "retry after N seconds" nothing is sent for N seconds."""
    import requests
    from bot import telegram as telegram_module

    clock, posts = [1000.0], []
    monkeypatch.setattr(telegram_module.time, "monotonic", lambda: clock[0])

    class Wait:
        def json(self):
            return {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 300}}

    monkeypatch.setattr(requests, "post", lambda _url, **_k: posts.append(1) or Wait())
    telegram = Telegram("T", "1")
    telegram.send("hello")
    telegram.flush()
    clock[0] += 120
    telegram.flush()
    assert len(posts) == 1
    clock[0] += 200
    telegram.flush()
    assert len(posts) == 2


def test_an_unreachable_telegram_is_not_tried_again_at_once(monkeypatch):
    """Each try can take ten seconds, so they must be spaced out."""
    import requests
    from bot import telegram as telegram_module

    clock, posts = [1000.0], []
    monkeypatch.setattr(telegram_module.time, "monotonic", lambda: clock[0])

    def down(_url, **_k):
        posts.append(1)
        raise requests.ConnectionError("no route")

    monkeypatch.setattr(requests, "post", down)
    telegram = Telegram("T", "1")
    telegram.send("hello")
    telegram.flush()
    clock[0] += 5
    telegram.flush()
    assert len(posts) == 1
    clock[0] += 30
    telegram.flush()
    assert len(posts) == 2


def test_without_telegram_settings_nothing_is_queued():
    telegram = Telegram(" ", "")
    telegram.send("hello")
    assert not telegram.configured and not telegram.outbox


def test_spaces_around_the_telegram_settings_do_not_matter():
    telegram = Telegram(" T \n", " 1 ")
    assert (telegram.token, telegram.chat_id) == ("T", "1") and telegram.configured


def test_only_the_newest_alerts_are_kept_while_telegram_is_away():
    telegram = Telegram("T", "1")
    for i in range(300):
        telegram.send(f"message {i}")
    assert len(telegram.outbox) == 200 and telegram.outbox[-1] == "message 299"


def test_a_message_is_dropped_only_after_five_refusals_of_its_own(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(telegram_module.time, "monotonic", lambda: clock[0])
    refused = {"ok": False, "error_code": 400, "description": "Bad Request"}
    replies = [refused] * 4 + [{"ok": True}, refused]
    telegram = Telegram("T", "1")
    telegram.call = lambda _method, **_k: replies.pop(0)
    telegram.send("first")
    telegram.send("second")
    for _ in range(5):  # "first" is refused four times and then taken; "second" is refused once
        telegram.flush()
        clock[0] += 61
    assert list(telegram.outbox) == ["second"] and not replies


def test_a_long_message_is_cut_to_what_telegram_accepts():
    """Telegram refuses anything over 4096 characters."""
    telegram = Telegram("T", "1", "[LIVE] ")
    telegram.send("x" * 10_000)
    assert len(telegram.outbox[0]) <= 4096 and telegram.outbox[0].startswith("[LIVE] x")


# __main__.py: what start.bat and update.bat rely on -------------------------


def _main(monkeypatch, argv, load=None):
    sent = []
    monkeypatch.setattr(cli.sys, "argv", ["bot", *argv])
    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    monkeypatch.setattr(cli, "keep_running", lambda: None)
    if load:
        monkeypatch.setattr(config, "load", load)
    monkeypatch.setattr(Telegram, "send", lambda _self, text: sent.append(text))
    monkeypatch.setattr(Telegram, "flush", lambda _self: sent.append("flushed"))
    with pytest.raises(SystemExit) as exit_:
        cli.main()
    return exit_.value.code, sent


def test_bad_settings_stop_start_bat_and_reach_the_user(monkeypatch, capsys):
    """Exit code 2 (no restart loop), and a message that is really sent."""

    def broken():
        raise config.ConfigError("symbols is empty")

    code, sent = _main(monkeypatch, ["run"], broken)
    assert code == cli.EXIT_CONFIG == 2
    assert sent == ["Bot stopped and will not restart by itself: symbols is empty", "flushed"]
    assert "Error: symbols is empty" in capsys.readouterr().out
    code, sent = _main(monkeypatch, ["status"], broken)
    assert code == 2 and sent == []  # the user is at the keyboard: no alert


def _stopped_by_bad_settings(monkeypatch, replies):
    """`run` with broken settings and a Telegram that gives `replies`. Returns what happened."""
    events = []

    def broken():
        raise config.ConfigError("symbols is empty")

    def call(_self, _method, **_params):
        events.append("ask Telegram")
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "T")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setattr(cli.sys, "argv", ["bot", "run"])
    monkeypatch.setattr(config, "load", broken)
    monkeypatch.setattr(Telegram, "call", call)
    monkeypatch.setattr(telegram_module.time, "monotonic", lambda: 1000.0 + 30 * events.count("wait 30"))
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: events.append(f"wait {seconds}"))
    with pytest.raises(SystemExit) as exit_:
        cli.main()
    assert exit_.value.code == cli.EXIT_CONFIG
    return events


def test_bad_settings_wait_for_the_internet_to_tell_the_user(monkeypatch, capsys):
    """At sign-in the bot may start before the internet is up."""
    offline = requests.ConnectionError("no route")
    events = _stopped_by_bad_settings(monkeypatch, [offline, offline, {"ok": True}])
    assert events == ["ask Telegram", "wait 30", "ask Telegram", "wait 30", "ask Telegram"]
    assert capsys.readouterr().out.count("Telegram cannot be reached yet") == 1
    events = _stopped_by_bad_settings(monkeypatch, [offline])
    assert events.count("ask Telegram") == 10 and events[-1] == "wait 30"  # then it gives up


def test_bad_settings_do_not_wait_for_a_telegram_that_says_no(monkeypatch, capsys):
    """A wrong token or chat id does not get better by waiting."""
    no = {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
    assert _stopped_by_bad_settings(monkeypatch, [no]) == ["ask Telegram"]
    assert "cannot be reached" not in capsys.readouterr().out
    busy = {"ok": False, "error_code": 429, "parameters": {"retry_after": 20}}
    events = _stopped_by_bad_settings(monkeypatch, [busy, {"ok": True}])
    assert events == ["ask Telegram", "wait 30", "ask Telegram"]  # "too many requests" passes


def test_a_second_copy_ends_quietly(cfg, monkeypatch, capsys):
    """Starting it twice by mistake must not send a false "bot stopped" alarm."""
    first = cli.single_instance()
    try:
        code, sent = _main(monkeypatch, ["run"], lambda: cfg)
    finally:
        first.close()
    assert code == 2 and sent == []
    assert "already running" in capsys.readouterr().out


def test_update_is_refused_while_the_bot_runs(monkeypatch, capsys):
    """update.bat stops only if "stopped" says the bot is running (exit code 3)."""
    first = cli.single_instance()
    try:
        code, _sent = _main(monkeypatch, ["stopped"])
    finally:
        first.close()
    assert code == cli.EXIT_RUNNING == 3 and "The bot is running" in capsys.readouterr().out
    monkeypatch.setattr(cli.sys, "argv", ["bot", "stopped"])
    cli.main()  # not running: returns normally, exit code 0


def test_update_works_even_if_the_settings_are_broken(monkeypatch, capsys):
    """update.bat asks "stopped" first, and the update may be what repairs the settings."""

    def broken():
        raise config.ConfigError("symbols is empty")

    monkeypatch.setattr(config, "load", broken)
    monkeypatch.setattr(cli.sys, "argv", ["bot", "stopped"])
    cli.main()
    assert capsys.readouterr().out == ""


def test_a_telegram_fault_never_shows_the_token(cfg, monkeypatch, capsys):
    def unreachable(_self):
        raise requests.ConnectionError("https://api.telegram.org/botSECRET/getUpdates")

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "SECRET")
    monkeypatch.setattr(Telegram, "chats", unreachable)
    code, _sent = _main(monkeypatch, ["telegram-id"], lambda: cfg)
    out = capsys.readouterr().out
    assert code == 1 and "Telegram is unreachable (ConnectionError)" in out
    assert "SECRET" not in out


def test_a_wrong_telegram_token_is_explained_in_plain_words(cfg, monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "wrong")
    refused = {"ok": False, "error_code": 401, "description": "Unauthorized"}
    monkeypatch.setattr(Telegram, "call", lambda _self, _method, **_k: refused)
    code, _sent = _main(monkeypatch, ["telegram-id"], lambda: cfg)
    assert code == 1
    said = "Error: Telegram said: Unauthorized. Check TELEGRAM_BOT_TOKEN in .env.\n"
    assert capsys.readouterr().out == said


def test_check_reports_telegram_trouble_without_showing_the_token(cfg, tmp_path, monkeypatch, capsys):
    client, _site = kraken_site(cfg)
    refuses = lambda *_a, **_k: {"ok": False, "description": "Unauthorized"}
    code, out = run_check(cfg, client, tmp_path, monkeypatch, capsys, telegram=refuses)
    assert code == 1 and "FAIL  Telegram: Unauthorized" in out

    def unreachable(*_a, **_k):
        raise requests.ConnectionError("https://api.telegram.org/botSECRET/sendMessage")

    code, out = run_check(cfg, client, tmp_path, monkeypatch, capsys, telegram=unreachable)
    assert code == 1 and "FAIL  Telegram: ConnectionError" in out and "SECRET" not in out


def test_check_notices_capital_too_small_for_the_exchange(cfg, tmp_path, monkeypatch, capsys):
    small = dataclasses.replace(cfg, capital=10.0)  # a quarter of it is under the 5 USD minimum
    client, _site = kraken_site(small)
    code, out = run_check(small, client, tmp_path, monkeypatch, capsys)
    assert code == 1
    assert f"FAIL  {SYM}: capital is too small for this exchange's minimum order" in out


def test_check_notices_too_little_price_history(cfg, tmp_path, monkeypatch, capsys):
    import time

    now = int(time.time())
    few = lambda _query: {"error": [], "result": {"BTCUSD": [
        [t, "100", "101", "99", "100", "100", "1", 5]
        for t in range(now - now % 14400 - 100 * 14400, now, 14400)
    ]}}
    client, _site = kraken_site(cfg, **{"/0/public/OHLC": few})
    code, out = run_check(cfg, client, tmp_path, monkeypatch, capsys)
    assert code == 1 and f"FAIL  {SYM}: only 100 of 600 candles available" in out


@pytest.mark.parametrize("answer", [{"not_held": True}, {"sold_at": 100.0}])
def test_after_a_resolve_the_signal_of_that_moment_is_not_acted_on(live, monkeypatch, answer):
    """The frozen order may itself have been the answer to that signal."""
    lost = ccxt.RequestTimeout("lost")
    if "not_held" in answer:  # the buy got no answer: nothing in the ledger
        live.client.fail_create = lambda _side, _params: lost
    else:  # bought, and the stop-loss order got no answer
        live.client.fail_create = lambda _side, params: lost if params else None
    live.tick(enter=True)
    assert SYM in live.store.pending()
    live.client.fail_create = None
    resolve(live, monkeypatch, SYM, **answer)
    assert live.pos is None and not live.store.pending()
    live.tick(enter=True)  # a new candle, and the signal still says buy
    assert live.pos is None
    live.tick(enter=True)
    assert live.pos


def test_still_held_gets_a_new_stop_whatever_became_of_the_old_one(live, monkeypatch):
    live.tick(enter=True)
    old = live.pos.stop_id
    live.store.set_pending(SYM, f"stop {old} was cancelled after a partial fill")
    resolve(live, monkeypatch, SYM, still_held=True)
    assert live.pos.stop_id is None and not live.store.pending()
    live.engine.tick()
    assert live.pos.stop_id not in (None, old)


def test_a_sale_recorded_by_hand_is_charged_the_usual_fee(live, monkeypatch):
    live.tick(enter=True)  # 2 coins at 100, plus 0.80 in fees
    resolve(live, monkeypatch, SYM, sold_at=100.0)
    assert live.store.trade_stats() == (1, 0, pytest.approx(-1.6))


def test_paper_mode_gets_the_paper_broker_and_live_mode_the_real_one(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    engine = cli.build(cfg)
    assert type(engine.broker) is PaperBroker and not engine.market.client.apiKey
    engine.store.close()
    monkeypatch.setenv("EXCHANGE_API_KEY", "k")
    monkeypatch.setenv("EXCHANGE_API_SECRET", "s")
    engine = cli.build(dataclasses.replace(cfg, mode="live"))
    assert type(engine.broker) is LiveBroker and engine.market.client.apiKey == "k"
    engine.store.close()


def test_resume_after_a_drawdown_halt_lets_the_bot_buy_again(paper, monkeypatch):
    """Without the new peak the halt would come straight back."""
    monkeypatch.setattr(cli, "open_store", lambda _cfg: paper.store)
    paper.engine.tick()
    paper.store.set(cash="800.0")
    paper.now += 86_400_000
    paper.engine.tick()
    assert paper.store.get("halted") == engine_module.DRAWDOWN
    cli.cmd_resume(paper.cfg, None)
    paper.messages.clear()
    paper.tick(enter=True)
    assert paper.pos and not paper.store.get("halted")
    assert not any("HALTED" in m for m in paper.messages)


def test_not_held_does_not_unfreeze_a_pair_the_ledger_still_holds(live, monkeypatch, capsys):
    live.client.fail_create = lambda _side, params: ccxt.RequestTimeout("lost") if params else None
    live.tick(enter=True)
    resolve(live, monkeypatch, SYM, not_held=True)
    assert "--sold-at" in capsys.readouterr().out
    assert live.pos and SYM in live.store.pending()


# windows.py ------------------------------------------------------------------


def test_the_startup_line_survives_command_prompt(monkeypatch):
    from bot import windows

    plain = windows.startup_line(r"C:\Users\Sam\AI-TRADING-BOT\start.bat", "cp437")
    assert plain == b'@"C:\\Users\\Sam\\AI-TRADING-BOT\\start.bat"\r\n'
    # Command Prompt would swallow a single percent sign; "&" and brackets are safe in quotes.
    odd = windows.startup_line(r"D:\100% crypto & co (2)\start.bat", "cp437")
    assert odd == b'@"D:\\100%% crypto & co (2)\\start.bat"\r\n'
    assert windows.startup_line("C:\\J\u00fcrgen\\start.bat", "cp437") == b'@"C:\\J\x81rgen\\start.bat"\r\n'
    with pytest.raises(config.ConfigError, match="plain letters"):
        windows.startup_line("C:\\\u0416\u0443\u043a\\start.bat", "cp437")  # not in this code page


def test_autostart_writes_the_startup_file(tmp_path, monkeypatch, capsys):
    from bot import windows

    def broken():
        raise config.ConfigError("symbols is empty")

    monkeypatch.setattr(config, "load", broken)  # autostart needs no settings
    monkeypatch.setattr(windows.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(windows, "startup_line", lambda path: f"@{path}".encode())
    link = tmp_path / windows.STARTUP_FILE.replace("\\", "/")
    monkeypatch.setattr(windows, "STARTUP_FILE", str(link.relative_to(tmp_path)))
    with pytest.raises(config.ConfigError, match="Could not turn autostart on"):
        windows.autostart(tmp_path)  # the Startup folder is missing
    link.parent.mkdir(parents=True)
    (tmp_path / "start.bat").write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.sys, "argv", ["bot", "autostart"])
    cli.main()
    assert link.read_bytes() == f"@{tmp_path / 'start.bat'}".encode()
    assert "Autostart is on" in capsys.readouterr().out


def test_autostart_bat_turns_it_off_without_python():
    """Python or its packages may be the very thing that is broken."""
    from bot import windows

    lines = (config.ROOT / "autostart.bat").read_text().splitlines()
    off = lines[lines.index(":off") + 1]
    assert off == f'del "%APPDATA%\\{windows.STARTUP_FILE}" 2>nul'  # the file Python writes
    asks_python = lines.index("if not exist .venv\\Scripts\\python.exe goto nosetup")
    assert lines.index('if /i "%~1"=="off" goto off') < asks_python


def test_the_window_is_told_not_to_pause_and_the_pc_not_to_sleep(monkeypatch):
    import ctypes

    from bot import windows

    asked = {}

    def read_mode(_handle, mode):
        mode._obj.value = 0x01F7  # what Windows reports for a new Command Prompt window
        return 1

    kernel = type("Kernel32", (), {})()
    kernel.SetThreadExecutionState = lambda flags: asked.update(awake=flags) or 1
    kernel.GetStdHandle = lambda _which: 7
    kernel.GetConsoleMode = read_mode
    kernel.SetConsoleMode = lambda handle, mode: asked.update(handle=handle, mode=mode) or 1
    monkeypatch.setattr(windows.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_k: kernel, raising=False)
    windows.keep_running()
    assert asked["awake"] == 0x80000001  # no sleep while the bot runs
    # QuickEdit (0x40) off, or one click in the window would freeze the bot. 0x80 makes
    # Windows accept that change. Every other setting stays as it was.
    assert asked["handle"] == 7 and asked["mode"] == 0x01F7 & ~0x40 | 0x80


def test_autostart_is_for_windows(monkeypatch, tmp_path):
    from bot import windows

    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(windows.sys, "platform", "linux")
    with pytest.raises(config.ConfigError, match="Windows only"):
        windows.autostart(tmp_path)
    monkeypatch.setattr(windows.sys, "platform", "win32")
    monkeypatch.delenv("APPDATA")
    with pytest.raises(config.ConfigError, match="Windows only"):
        windows.autostart(tmp_path)


# strategy.py, config.py, backtest.py ---------------------------------------


def _candles(closes):
    return [[i * STEP, c, c * 1.001, c * 0.999, c, 1.0] for i, c in enumerate(closes)]


def test_entry_needs_a_fresh_uptrend_above_the_trend_line_and_a_calm_rsi():
    """The buy rules in the README, one at a time."""
    from bot.strategy import signals

    rules = config.StrategyConfig(fast_ema=2, slow_ema=4, trend_ema=8, rsi_period=3, rsi_max=75,
                                  atr_period=3, atr_stop=2.5)
    calm = dataclasses.replace(rules, rsi_max=100)
    dip = [99.0, 98.5, 98.0, 98.2, 98.0, 98.3, 98.1]
    up = [100.5, 100.4, 101.0, 100.8, 101.5, 101.2, 102.0]

    def entries(closes, strategy):
        return [i for i, s in enumerate(signals(_candles(closes), strategy)) if s.enter]

    # A dip, then the fast average crosses the slow one with price above the trend line:
    # one entry, on the candle where that becomes true, and none on the later candles.
    assert entries([100.0] * 40 + dip + up, calm) == [47]
    # The same candle is skipped if RSI is above rsi_max (it is 88 there).
    assert entries([100.0] * 40 + dip + up, rules) == []
    # A bounce in a long fall crosses the averages too, but under the trend line: no entry.
    fall = [200.0] * 30 + [200.0 - 2 * i for i in range(1, 26)] + [151.5, 153.0, 154.0]
    assert entries(fall, calm) == []
    # Nothing is bought before the averages have had `warmup` candles.
    assert len([100.0] * 8 + dip + up[:2]) < rules.warmup
    assert entries([100.0] * 8 + dip + up[:2], calm) == []


def test_the_averages_are_the_textbook_ones():
    assert ema([1.0, 2.0, 3.0], 3) == pytest.approx([1.0, 1.5, 2.25])
    # RSI and ATR use Wilder's smoothing: each new value counts for 1/period.
    assert rsi([10.0, 11.0, 10.0, 12.0], 2) == pytest.approx([50.0, 100.0, 100 / 3, 900 / 11])
    # A gap between two candles belongs to the second one's range: 15 - 10 here, not 15 - 13.
    candles = [[0, 10.0, 11.0, 9.0, 10.0, 1.0], [1, 14.0, 15.0, 13.0, 14.0, 1.0]]
    assert atr(candles, 3) == pytest.approx([2.0, 3.0])


def test_the_exit_signal_is_only_the_fast_average_falling_below_the_slow_one():
    rules = config.StrategyConfig(fast_ema=2, slow_ema=4, trend_ema=30, rsi_period=3, rsi_max=100,
                                  atr_period=3, atr_stop=2.5)
    flat = signals(_candles([100.0] * 20), rules)
    assert not any(s.exit for s in flat)  # equal averages are no reason to sell
    # Far below the trend line and turning up: the fast average is above the slow one again.
    dip = signals(_candles([100.0] * 40 + [90.0] * 10 + [90.5, 91.0, 91.5]), rules)
    assert not dip[-1].exit and not dip[-1].enter
    assert any(s.exit for s in dip[40:50])  # it did say sell on the way down


def test_no_coins_are_bought_with_money_the_bot_does_not_have(cfg):
    assert position_size(1000, 0, 100, 90, 0, cfg.risk) == 0
    assert position_size(1000, -50, 100, 90, 0, cfg.risk) == 0
    assert position_size(0, 100, 100, 90, 0, cfg.risk) == 0


@pytest.mark.parametrize("old,new,message", [
    ("risk_per_trade = 0.01", "risk_per_trade = 0.5", "risk_per_trade must be between"),
    ('symbols = ["BTC/USD", "ETH/USD"]', 'symbols = ["BTC/USD", "ETH/EUR"]', "share one quote"),
    ('symbols = ["BTC/USD", "ETH/USD"]', 'symbols = ["BTC/USD:USD"]', "must be spot pairs"),
    ('symbols = ["BTC/USD", "ETH/USD"]', "symbols = []", "symbols is empty"),
    ('symbols = ["BTC/USD", "ETH/USD"]', 'symbols = ["BTC/USD", "BTC/USD"]', "has duplicates"),
    ("capital = 1000.0", "capital = 0", "capital must be above 0"),
    ('mode = "paper"', 'mode = "demo"', 'mode must be "paper" or "live"'),
    ('timeframe = "4h"', 'timeframe = "2h"', "timeframe must be one of 15m, 30m, 1h, 4h, 1d"),
    ("poll_seconds = 60", "poll_seconds = 5", "poll_seconds must be at least 10"),
    ("fast_ema = 20", "fast_ema = 60", "need fast_ema < slow_ema < trend_ema"),
    ("rsi_period = 14", "rsi_period = 1", "rsi_period and atr_period must be above 1"),
    ("atr_stop = 2.5", "atr_stop = 0", "atr_stop must be above 0"),
    ("max_position = 0.25", "max_position = 1.5", "max_position must be between 0 and 1"),
    ("daily_loss_limit = 0.03", "daily_loss_limit = 1.0", "daily_loss_limit must be between"),
    ("max_drawdown = 0.15", "max_drawdown = 0", "max_drawdown must be between 0 and 1"),
    ("slippage = 0.0005", "slippage = 0.5", "slippage must be a fraction"),
])
def test_more_wrong_values_in_config_are_reported(old, new, message, tmp_path):
    text = (config.ROOT / "config.default.toml").read_text()
    assert text.count(old) == 1
    path = tmp_path / "config.toml"
    path.write_text(text.replace(old, new))
    with pytest.raises(config.ConfigError, match=message):
        config.load(path)


def test_live_mode_only_on_the_tested_exchanges_and_with_both_keys(cfg, monkeypatch):
    monkeypatch.setenv("I_ACCEPT_LIVE_TRADING_RISK", "yes")
    monkeypatch.setenv("EXCHANGE_API_KEY", "k")
    with pytest.raises(config.ConfigError, match="EXCHANGE_API_SECRET"):
        config.validate(dataclasses.replace(cfg, mode="live"))
    monkeypatch.setenv("EXCHANGE_API_SECRET", "s")
    config.validate(dataclasses.replace(cfg, mode="live"))
    with pytest.raises(config.ConfigError, match="live mode supports only"):
        config.validate(dataclasses.replace(cfg, mode="live", exchange="bitstamp"))


def test_the_risk_line_in_env_may_be_typed_in_capitals(cfg, monkeypatch):
    monkeypatch.setenv("EXCHANGE_API_KEY", "k")
    monkeypatch.setenv("EXCHANGE_API_SECRET", "s")
    live_cfg = dataclasses.replace(cfg, mode="live")
    for answer in (" YES ", "Yes"):
        monkeypatch.setenv("I_ACCEPT_LIVE_TRADING_RISK", answer)
        config.validate(live_cfg)
    for answer in ("y", "no", ""):
        monkeypatch.setenv("I_ACCEPT_LIVE_TRADING_RISK", answer)
        with pytest.raises(config.ConfigError, match="I_ACCEPT_LIVE_TRADING_RISK=yes"):
            config.validate(live_cfg)


def _replay(cfg, monkeypatch, extra, buy_after, fee=0.0, slippage=0.0):
    """Flat candles at 100 after the warm-up, with a buy signal on the candles named."""
    n = cfg.strategy.warmup
    candles = [[i * STEP, 100.0, 101.0, 99.0, 100.0, 1.0] for i in range(n + extra)]
    sigs = [Signal(False, False, 2.0)] * len(candles)
    for i in buy_after:
        sigs[n + i] = Signal(True, False, 2.0)  # bought at the next open, stop at 95
    monkeypatch.setattr(backtest, "signals", lambda _c, _s: sigs)
    return n, candles, dataclasses.replace(cfg, costs=config.Costs(fee=fee, slippage=slippage))


def test_backtest_trades_nothing_before_the_averages_have_settled(cfg, monkeypatch):
    _n, candles, free = _replay(cfg, monkeypatch, 4, buy_after=[-2])
    assert backtest.run(candles, free).trades == []


def test_backtest_pays_slippage_on_the_way_in_and_on_the_way_out(cfg, monkeypatch):
    _n, candles, slipping = _replay(cfg, monkeypatch, 3, buy_after=[0], slippage=0.01)
    assert backtest.run(candles, slipping).trades == [pytest.approx(2.0 * (99.0 - 101.0))]


def test_backtest_measures_drawdown_from_the_highest_point(cfg, monkeypatch):
    n, candles, free = _replay(cfg, monkeypatch, 4, buy_after=[0])
    candles[n + 2] = [(n + 2) * STEP, 100.0, 151.0, 99.0, 150.0, 1.0]  # 1000 becomes 1100
    candles[n + 3] = [(n + 3) * STEP, 150.0, 151.0, 99.0, 100.0, 1.0]  # and 1000 again
    assert backtest.run(candles, free).max_drawdown == pytest.approx(100 / 1100)
    # Also if the test ends at a new high: the fall on the way there still counts.
    candles.append([(n + 4) * STEP, 100.0, 201.0, 99.0, 200.0, 1.0])  # and 1200 at the end
    result = backtest.run(candles, free)
    assert result.final == pytest.approx(1200) and result.max_drawdown == pytest.approx(100 / 1100)


def test_backtest_buys_nothing_more_on_a_day_that_lost_too_much(cfg, monkeypatch):
    n, candles, free = _replay(cfg, monkeypatch, 6, buy_after=[0, 2])
    assert n * STEP % 86_400_000 == 0  # candle n opens a day, and six candles make one
    for i in range(n + 2, len(candles)):  # a fall far through the stop: 10% of the money gone
        candles[i] = [i * STEP, 50.0, 51.0, 49.0, 50.0, 1.0]
    assert backtest.run(candles, free).trades == [pytest.approx(-100.0)]


def test_the_backtest_report_counts_wins_and_losses(cfg, monkeypatch):
    n = cfg.strategy.warmup
    candles = [[i * STEP, 100.0, 101.0, 99.0, 100.0, 1.0] for i in range(n + 7)]
    result = backtest.Result(final=1010.0, max_drawdown=0.05, trades=[30.0, -20.0], buy_hold=0.1)
    monkeypatch.setattr(backtest, "run", lambda _candles, _cfg: result)
    lines = backtest.report(SYM, candles, cfg).splitlines()
    assert lines[0] == SYM
    assert {line[:32].strip(): line[32:].strip() for line in lines[1:]} == {
        "Period": "1 days",
        "Strategy return": "+1.00%",
        "Buy and hold (100% invested)": "+10.00%",
        "Max drawdown": "5.00%",
        "Trades": "2",
        "Win rate": "50%",
        "Profit factor": "1.50",
    }


# store.py --------------------------------------------------------------------


def test_the_ledger_books_a_buy_and_unfreezes_the_pair_in_one_step():
    store = Store(":memory:", 1000)
    store.set_pending(SYM, "market buy 2, order O1")
    store.open_position(SYM, Fill(2.0, 200.0, 0.8), 95.0)
    assert store.pending() == {} and store.number("cash") == pytest.approx(799.2)


def test_a_trade_that_made_nothing_is_not_counted_as_won():
    store = Store(":memory:", 1000)
    pos = store.open_position(SYM, Fill(1.0, 100.0, 0.0), 95.0)
    store.close_position(pos, Fill(1.0, 100.0, 0.0), "test")
    assert store.trade_stats() == (1, 0, 0.0)


def test_new_capital_also_lifts_the_daily_loss_block():
    store = Store(":memory:", 1000)
    store.set(day="2026-01-01", loss_day="2026-01-01")
    store.reset_capital(500)
    assert store.get("loss_day") == "" and store.number("day_start") == 500


def test_new_capital_is_booked_in_one_step(tmp_path):
    """Between reading what the open positions cost and writing the new cash, the
    running bot must not be able to book a trade."""
    path = tmp_path / "ledger.db"
    store = Store(path, 1000)
    bot = sqlite3.connect(path, timeout=0)
    read = store.positions

    def positions():
        found = read()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            bot.execute("INSERT INTO pending VALUES ('BTC/USD', 'market buy 2', 0)")
        return found

    store.positions = positions
    try:
        store.reset_capital(500)
    finally:
        bot.close()
    assert store.number("cash") == 500 and store.pending() == {}
    store.close()


def test_a_command_in_another_window_waits_for_the_bot_to_finish_writing(tmp_path):
    path = tmp_path / "ledger.db"
    store = Store(path, 1000)
    writing, done = threading.Event(), threading.Event()

    def bot():
        ledger = sqlite3.connect(path)
        ledger.execute("BEGIN IMMEDIATE")  # in the middle of booking a trade
        writing.set()
        done.wait(0.3)
        ledger.commit()
        ledger.close()

    thread = threading.Thread(target=bot)
    thread.start()
    try:
        assert writing.wait(5)
        store.set(halted="paused by you")  # "pause", typed at that very moment
    finally:
        done.set()
        thread.join()
    assert store.get("halted") == "paused by you"
    store.close()


def test_backtest_sells_at_the_stop_and_at_the_open_after_a_gap(cfg, monkeypatch):
    """The stop-loss in the backtest."""
    from bot import backtest
    from bot.strategy import Signal

    n = cfg.strategy.warmup
    candles = [[i * STEP, 100.0, 101.0, 99.0, 100.0, 1.0] for i in range(n + 4)]
    sigs = [Signal(False, False, 2.0)] * len(candles)
    sigs[n] = Signal(True, False, 2.0)  # bought at the open of candle n + 1, stop at 95
    monkeypatch.setattr(backtest, "signals", lambda _c, _s: sigs)
    free = dataclasses.replace(cfg, costs=config.Costs(fee=0.0, slippage=0.0))

    candles[n + 2] = [(n + 2) * STEP, 100.0, 100.0, 94.0, 99.0, 1.0]  # dips through the stop, closes above
    dipped = backtest.run(candles, free)
    assert dipped.trades == [pytest.approx(-2.0 * 5)]  # 2 coins (1% risk), sold at 95

    candles[n + 2] = [(n + 2) * STEP, 90.0, 91.0, 89.0, 90.0, 1.0]  # opens far below the stop
    gapped = backtest.run(candles, free)
    assert gapped.trades == [pytest.approx(-2.0 * 10)]  # sold at the open, not at 95

    costly = backtest.run(candles, dataclasses.replace(cfg, costs=config.Costs(fee=0.01, slippage=0.0)))
    assert costly.trades == [pytest.approx(2.0 * 90 * 0.99 - 2.0 * 100 * 1.01)]  # a fee on both sides


# What the bot tells its owner must be true ---------------------------------


def _held_and_frozen(live):
    """Bought, but the answer to the stop-loss order was lost."""
    live.client.fail_create = lambda _side, params: ccxt.RequestTimeout("lost") if params else None
    live.tick(enter=True)
    live.client.fail_create = None
    assert live.pos and SYM in live.store.pending()


def test_still_held_does_not_promise_a_stop_loss_while_the_bot_is_stopped(live, monkeypatch, capsys):
    _held_and_frozen(live)
    resolve(live, monkeypatch, SYM, still_held=True)
    said = capsys.readouterr().out
    assert "NO stop-loss" in said and "within a minute" not in said
    assert not live.store.pending() and live.pos.stop_id is None


def test_still_held_says_that_the_running_bot_places_the_stop_loss(live, monkeypatch, capsys):
    _held_and_frozen(live)
    lock = cli.single_instance()  # the bot is running
    try:
        resolve(live, monkeypatch, SYM, still_held=True)
    finally:
        lock.close()
    said = capsys.readouterr().out
    assert "within a minute" in said and "NO stop-loss" not in said
    live.engine.tick()
    assert live.pos.stop_id  # and so it does


def test_still_held_changes_nothing_if_it_cannot_tell_whether_the_bot_runs(live, monkeypatch):
    _held_and_frozen(live)

    def port_trouble():
        raise config.ConfigError("Cannot use local port")

    monkeypatch.setattr(cli, "running", port_trouble)
    with pytest.raises(config.ConfigError):
        resolve(live, monkeypatch, SYM, still_held=True)
    assert SYM in live.store.pending()


def test_status_says_when_a_stop_loss_is_not_confirmed_on_the_exchange(live):
    live.tick(enter=True)
    assert live.pos.stop_id and "not confirmed" not in live.engine.summary()
    live.store.set_stop(SYM, None)  # what "resolve --still-held" leaves behind
    holding = next(line for line in live.engine.summary().splitlines() if line.startswith("Holding"))
    assert holding.endswith("stop 95 (not confirmed on the exchange)")


def test_status_in_paper_mode_does_not_speak_of_orders_on_an_exchange(paper):
    paper.tick(enter=True)
    paper.store.set_stop(SYM, None)
    assert paper.pos and "not confirmed" not in paper.engine.summary()


def test_resume_and_status_say_that_the_daily_loss_limit_still_blocks_buys(paper, monkeypatch, capsys):
    monkeypatch.setattr(cli, "open_store", lambda _cfg: paper.store)
    paper.engine.tick()
    assert "New buys are off" not in paper.engine.summary()
    paper.store.set(cash="960.0")  # 4% down today, and the limit is 3%
    paper.engine.tick()
    last = f"New buys are off: {engine_module.DAILY_LOSS}"
    assert paper.engine.summary().splitlines()[-1] == last
    cli.cmd_resume(paper.cfg, None)
    said = capsys.readouterr().out
    assert said == f"Resumed in paper mode, but new buys stay off for today: {engine_module.DAILY_LOSS}.\n"
    paper.tick(enter=True)
    assert paper.pos is None  # and so they do
    assert paper.messages[-1] == f"Skipped a {SYM} buy signal: {engine_module.DAILY_LOSS}"
    assert engine_module.DAILY_LOSS.endswith("buying again after 00:00 UTC")

    cli.cmd_pause(paper.cfg, None)  # a pause is the one reason shown while it lasts
    assert paper.engine.summary().splitlines()[-1] == "New buys are off: paused by you"
    assert paper.engine.summary().count("New buys are off") == 1

    paper.now += 86_400_000  # the next day, before the bot's first round
    capsys.readouterr()
    cli.cmd_resume(paper.cfg, None)
    assert capsys.readouterr().out == "New buys are on again in paper mode.\n"
    assert "New buys are off" not in paper.engine.summary()


def test_a_fall_during_a_pause_is_reported_and_one_resume_lifts_both(paper, monkeypatch, capsys):
    monkeypatch.setattr(cli, "open_store", lambda _cfg: paper.store)
    paper.engine.tick()
    cli.cmd_pause(paper.cfg, None)
    paper.store.set(cash="800.0")  # 20% below the peak
    paper.now += 86_400_000  # the next day, so that only the drawdown limit counts
    paper.engine.tick()
    paper.engine.tick()
    assert len([m for m in paper.messages if m.startswith("HALTED: equity 800.00 is 20.0%")]) == 1
    assert paper.engine.summary().splitlines()[-1] == f"New buys are off: {engine_module.DRAWDOWN}"
    cli.cmd_resume(paper.cfg, None)
    assert "New buys are on again in paper mode." in capsys.readouterr().out
    paper.messages.clear()
    paper.tick(enter=True)
    assert paper.pos and not any("HALTED" in m for m in paper.messages)


@pytest.mark.parametrize("cash, shown", [("-3.75", "-3.75"), ("0.0", "0.00")])
def test_money_that_is_used_up_is_said_in_words(paper, monkeypatch, cash, shown):
    """Dividing by a peak of zero gave "ZeroDivisionError" in place of the alert."""
    monkeypatch.setattr(cli, "open_store", lambda _cfg: paper.store)
    paper.engine.tick()
    paper.store.set(cash=cash)  # possible after capital was lowered below what a position cost
    paper.now += 86_400_000
    for _ in range(2):  # the second time after a "resume", which cannot help here
        paper.messages.clear()
        paper.engine.tick()
        halted = [m for m in paper.messages if m.startswith("HALTED")]
        assert len(halted) == 1 and f"is used up (equity {shown} USD)" in halted[0]
        assert "raise capital in config.toml, restart the bot and run:" in halted[0]
        assert "%" not in halted[0]
        assert not any(m.startswith("Error") for m in paper.messages)
        assert paper.store.get("halted") == engine_module.DRAWDOWN
        cli.cmd_resume(paper.cfg, None)


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="Windows cannot change the time zone for one test")
def test_the_bots_day_ends_at_midnight_utc_wherever_the_pc_is(monkeypatch):
    monkeypatch.setattr(Engine, "_now_ms", staticmethod(lambda: 1_700_000_000_000))
    before = os.environ.get("TZ")
    os.environ["TZ"] = "NZT-13"  # thirteen hours ahead of UTC: the 15th there already
    time.tzset()
    try:
        assert Engine.today() == "2023-11-14"  # 22:13 UTC
    finally:
        os.environ.pop("TZ")
        if before is not None:
            os.environ["TZ"] = before
        time.tzset()


def test_the_daily_summary_gives_no_percentage_of_nothing(paper):
    paper.engine.tick()
    paper.store.set(day_start="0.0")
    paper.now += 86_400_000
    paper.engine.tick()
    summary = [m for m in paper.messages if m.startswith("Summary since")]
    assert len(summary) == 1 and summary[0].splitlines()[0].endswith(": +1,000.00 USD")
    paper.now += 86_400_000
    paper.engine.tick()
    assert paper.messages[-1].splitlines()[0].endswith(": +0.00 USD (+0.00%)")


def test_backtest_counts_the_cost_of_the_last_sale_in_the_drawdown(cfg, monkeypatch):
    """A test that ends while holding: the loss shown must not be larger than the drawdown."""
    _n, candles, costly = _replay(cfg, monkeypatch, 3, buy_after=[0], fee=0.01)
    result = backtest.run(candles, costly)
    assert result.final < cfg.capital
    assert result.max_drawdown == pytest.approx(1 - result.final / cfg.capital)

    n, candles, costly = _replay(cfg, monkeypatch, 4, buy_after=[0], fee=0.01)
    candles[n + 2] = [(n + 2) * STEP, 100.0, 100.0, 96.0, 97.0, 1.0]  # a dip, deeper than the end
    result = backtest.run(candles, costly)
    assert result.max_drawdown == pytest.approx(2 * (1 - result.final / cfg.capital))


@pytest.mark.parametrize("exchange", ["kraken", "bitstamp"])
def test_the_backtest_note_about_missing_history_fits_the_exchange(cfg, monkeypatch, capsys, exchange):
    client = FakeClient()
    client.id = exchange
    monkeypatch.setattr(cli, "connect", lambda _cfg, _name=None: client)
    n = cfg.strategy.warmup
    candles = [[i * STEP, 100.0, 101.0, 99.0, 100.0, 1.0] for i in range(n + 10)]
    monkeypatch.setattr(Market, "candles", lambda _self, _symbol, _count: candles)
    cli.cmd_backtest(cfg, type("Args", (), {"exchange": exchange, "days": 30, "symbols": None}))
    out = capsys.readouterr().out
    assert f"Note: {exchange} returned {n + 10} of {n + 180} candles. " in out
    assert ("Kraken only serves the latest 720; try --exchange bitstamp." in out) == (exchange == "kraken")
    assert ("It has no more for this pair" in out) == (exchange != "kraken")


# Time, and the risk limits inside one round ----------------------------------

ETH = "ETH/USD"


def _no_new_candles(rig, minutes, monkeypatch, sent=None):
    """One round a minute while the exchange keeps sending the same old candles."""
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: rig.now / 1000)
    step = rig.cfg.timeframe_ms
    rig.now += -rig.now % step  # a candle closes at this moment, and never arrives
    stale = [[rig.now - 2 * step]] * 650 if sent is None else sent
    rig.market.candles = lambda _s, _n, _now=None: stale
    for _ in range(minutes):
        rig.now += 60_000
        rig.engine.tick()
    return [m for m in rig.messages if "no new" in m]


@pytest.mark.parametrize("timeframe", ["15m", "30m", "1h", "4h", "1d"])
def test_missing_candles_are_reported_on_every_timeframe(cfg, monkeypatch, timeframe):
    """Counted from the newest candle due, the delay started again at each quarter of an hour."""
    rig = Rig(dataclasses.replace(cfg, timeframe=timeframe), False, monkeypatch)
    late = _no_new_candles(rig, 5 * 60, monkeypatch)
    assert late and "for 16 minutes" in late[0]


def test_the_alert_says_how_long_candles_have_really_been_missing(paper, monkeypatch):
    late = _no_new_candles(paper, 7 * 60, monkeypatch)
    assert len(late) == 2 and "for 16 minutes" in late[0]
    assert "for 376 minutes" in late[1]  # repeated six hours later, on 4h candles


def test_an_empty_answer_counts_from_the_first_candle_that_it_left_out(cfg, monkeypatch):
    rig = Rig(dataclasses.replace(cfg, timeframe="15m"), False, monkeypatch)
    late = _no_new_candles(rig, 40, monkeypatch, sent=[])
    assert late and "for 16 minutes" in late[0]
    step = rig.cfg.timeframe_ms
    rig.market.candles = lambda _s, n, _now=None: [[rig.now - step - rig.now % step]] * n
    rig.engine.tick()  # candles come again
    rig.messages.clear()
    late = _no_new_candles(rig, 20, monkeypatch, sent=[])  # and stop again
    assert len(late) == 1 and "for 16 minutes" in late[0]


def test_the_alert_after_a_restart_still_says_since_when(paper, monkeypatch):
    """The exchange stopped while the bot was off: its newest candle says since when."""
    step = paper.cfg.timeframe_ms
    paper.now += -paper.now % step
    old = [[paper.now - 10 * step]] * 650  # eight more candles have closed since the next one was due
    late = _no_new_candles(paper, 1, monkeypatch, sent=old)
    assert len(late) == 1 and f"for {8 * 240 + 1} minutes" in late[0]


def test_a_candle_that_is_not_due_yet_does_not_hide_a_delay(paper, monkeypatch):
    """Whatever the exchange sends in place of the candle that is due, the delay is counted."""
    step = paper.cfg.timeframe_ms
    ahead = [[paper.now + 5 * step]] * 650
    late = _no_new_candles(paper, 20, monkeypatch, sent=ahead)
    assert len(late) == 1 and "for 16 minutes" in late[0]


def test_a_refused_timestamp_at_the_account_check_makes_the_bot_reload_too(live):
    """With no coin held on Binance, nothing else would measure the clock again before midnight."""
    reloads = []
    live.market.refresh = lambda: reloads.append(1)

    def refused():
        raise ccxt.InvalidNonce("binance -1021 Timestamp for this request was 1000ms ahead")

    live.client.fetch_balance = refused
    live.engine.tick()
    assert reloads == [1]

    def unreachable():
        raise ccxt.NetworkError("down")

    live.client.fetch_balance = unreachable  # any other trouble is only tried again
    live.engine.tick()
    assert reloads == [1]


def test_no_limits_are_worked_out_from_an_old_price_of_a_frozen_pair(cfg, monkeypatch):
    two = Rig(dataclasses.replace(cfg, symbols=[SYM, ETH]), True, monkeypatch)
    two.store.open_position(SYM, Fill(1.0, 100.0, 0.4), 95.0)
    two.store.set_pending(SYM, "market sell 1")
    two.engine.tick()  # the frozen pair's price is read once ...

    def ticker(symbol):
        if symbol == SYM:
            raise ccxt.BadSymbol("EQuery:Unknown asset pair")
        return {"last": 100.0}

    two.client.fetch_ticker = ticker
    two.tick(enter=True)  # ... and four hours later it cannot be read any more
    assert two.engine.no_buys == f"the bot holds {SYM} and cannot get its price"
    assert ETH not in two.store.positions()
    assert "now" not in two.engine.summary().splitlines()[2]  # nor is it shown as today's


@pytest.mark.parametrize("live_mode", [False, True])
def test_no_buy_in_the_round_whose_sale_reached_the_drawdown_limit(cfg, monkeypatch, live_mode):
    two = Rig(dataclasses.replace(cfg, symbols=[SYM, ETH]), live_mode, monkeypatch)
    asked = {}
    candles = two.market.candles
    two.market.candles = lambda s, n, t=None: asked.update(pair=s) or candles(s, n, t)
    wanted = {SYM: Signal(True, False, 2.0), ETH: Signal(False, False, 2.0)}
    monkeypatch.setattr(engine_module, "signals", lambda _c, _s: [wanted[asked["pair"]]])
    two.now += STEP
    two.engine.tick()  # buys BTC
    assert SYM in two.store.positions()
    # Equity stands a hair above the limit, as at the end of a long losing run.
    two.store.set(peak=repr(two.engine.equity() / 0.85 * 0.9995))
    wanted.update({SYM: Signal(False, True, 2.0), ETH: Signal(True, False, 2.0)})
    two.now += STEP
    two.engine.tick()  # BTC: the trend has ended, and the sale costs a fee. ETH: a buy signal.
    assert not two.store.positions()
    assert two.store.get("halted") == engine_module.DRAWDOWN
    assert two.messages[-1] == f"Skipped a {ETH} buy signal: {engine_module.DRAWDOWN}"
    assert len([m for m in two.messages if m.startswith("HALTED")]) == 1


def test_check_does_not_claim_a_clock_that_it_could_not_compare(cfg, tmp_path, monkeypatch, capsys):
    client, _site = kraken_site(cfg)
    client.has["fetchTime"] = False  # as on Bitstamp, and 40 more
    code, out = run_check(cfg, client, tmp_path, monkeypatch, capsys)
    assert code == 0 and "matches the exchange" not in out
    assert "OK    PC clock: not compared, because kraken does not tell its time." in out


def test_an_exchange_that_does_not_tell_its_time_leaves_this_pcs_clock_in_charge(paper, monkeypatch):
    monkeypatch.setattr(Engine, "clock_ms", 99_000)  # left over from an exchange that did
    paper.market.clock_error = lambda: None
    paper.engine.tick()
    assert Engine.clock_ms == 0 and not any("clock" in m for m in paper.messages)


# Kraken's request numbers ----------------------------------------------------


class Clocks:
    """The true time, this PC's clock, which may be wrong, and the steady clock."""

    def __init__(self, monkeypatch):
        self.true, self.pc_ahead = 1_800_000_000.0, 0.0
        monkeypatch.setattr(time, "time", lambda: self.true + self.pc_ahead)
        monkeypatch.setattr(time, "time_ns", lambda: round((self.true + self.pc_ahead) * 1000) * 10**6)
        monkeypatch.setattr(time, "monotonic", lambda: self.true - 1_799_990_000.0)

    @property
    def ms(self):
        return round(self.true * 1000)


class KrakenKey:
    """Kraken's servers, as one API key sees them: a private request is refused unless its
    number is higher than the last one that the key sent. They tell the true time."""

    def __init__(self, clocks):
        self.clocks, self.last, self.refused, self.numbers = clocks, 0, 0, []

    def serve(self, client, replies=None):
        true_time = lambda _query: {"error": [], "result": {"unixtime": int(self.clocks.true)}}
        balance = {"error": [], "result": {"ZUSD": {"balance": "850", "hold_trade": "0"}}}
        site = Site(client, (replies or {"/0/private/BalanceEx": balance}) | {"/0/public/Time": true_time})

        def request(method, url, data=None, **kwargs):
            if "/private/" in url:
                body = data.decode() if isinstance(data, bytes) else data
                number = int(dict(pair.split("=") for pair in body.split("&"))["nonce"])
                self.numbers.append(number)
                if number <= self.last:
                    self.refused += 1
                    reply = requests.Response()
                    reply.status_code, reply.reason = 200, "OK"
                    reply._content = b'{"error": ["EAPI:Invalid nonce"]}'
                    return reply
                self.last = number
            return site.request(method, url, data=data, **kwargs)

        client.session.request = request


def _kraken_window(cfg, monkeypatch, key, replies=None):
    """What one start of the bot, or one "check", gets from connect(): the real ccxt class."""
    monkeypatch.setenv("EXCHANGE_API_KEY", "k")
    monkeypatch.setenv("EXCHANGE_API_SECRET", "c2VjcmV0")
    client = exchange_module.connect(dataclasses.replace(cfg, mode="live"))
    client.set_markets(list(offline("kraken", cfg, SYM, {}).markets.values()))
    client.currencies_by_id = {"ZUSD": {"id": "ZUSD", "code": "USD"}}
    key.serve(client, replies)
    return client


def test_kraken_numbers_come_from_the_pc_clock_while_it_is_right(cfg, monkeypatch):
    clocks = Clocks(monkeypatch)
    client = _kraken_window(cfg, monkeypatch, KrakenKey(clocks))
    assert isinstance(client.nonce, KrakenNonce) and client.nonce() == clocks.ms
    for ahead in (20.0, -30.0, 30.0):  # a little off is still right: two windows then count alike
        clocks.pc_ahead = ahead
        assert Market(client, cfg).clock_error() == -ahead * 1000
        assert client.nonce() == clocks.ms + ahead * 1000
    clocks.pc_ahead = 30.5  # more than half a minute is not
    Market(client, cfg).clock_error()
    assert client.nonce() == clocks.ms


@pytest.mark.parametrize("ahead", [7200.0, -7200.0])
def test_kraken_numbers_follow_the_exchange_while_the_pc_clock_is_wrong(cfg, monkeypatch, ahead):
    clocks = Clocks(monkeypatch)
    client = _kraken_window(cfg, monkeypatch, KrakenKey(clocks))
    market = Market(client, cfg)
    clocks.pc_ahead = ahead
    assert client.nonce() == clocks.ms + ahead * 1000  # not compared yet
    assert market.clock_error() == -ahead * 1000
    assert client.nonce() == clocks.ms
    clocks.true += 42.0
    assert client.nonce() == clocks.ms
    # Windows puts the clock right between two looks at it. Had the number been the PC clock
    # plus the difference measured, it would now be two hours out, and the key with it.
    clocks.pc_ahead = 0.0
    clocks.true += 1.0
    assert client.nonce() == clocks.ms
    assert market.clock_error() == 0
    clocks.pc_ahead = 3.0
    assert client.nonce() == clocks.ms + 3000  # by the PC clock again


def test_only_kraken_gets_these_numbers(cfg, monkeypatch, tmp_path):
    """Binance signs with the time itself, which must stay the time."""
    monkeypatch.setenv("EXCHANGE_API_KEY", "k")
    monkeypatch.setenv("EXCHANGE_API_SECRET", "c2VjcmV0")
    live_cfg = dataclasses.replace(cfg, mode="live", exchange="binance")
    client = exchange_module.connect(live_cfg)
    assert not isinstance(client.nonce, KrakenNonce)
    store = Store(tmp_path / "live.db", 1000)
    store.set(nonce=2**62)
    LiveBroker(client, live_cfg, store)
    assert abs(client.nonce() - time.time() * 1000) < 60_000
    assert not isinstance(exchange_module.connect(cfg, "bitstamp").nonce, KrakenNonce)


def test_a_fast_clock_that_is_put_right_does_not_lock_the_key_out(cfg, monkeypatch, tmp_path):
    """Kraken refused the next start, and every "check", for as long as the clock had been ahead."""
    clocks, live_cfg = Clocks(monkeypatch), dataclasses.replace(cfg, mode="live")
    key = KrakenKey(clocks)
    clocks.pc_ahead = 7200.0  # two hours fast, and not noticed yet
    bot = LiveBroker(_kraken_window(cfg, monkeypatch, key), live_cfg, Store(tmp_path / "live.db", 1000))
    assert bot.free() == 850 and key.last == clocks.ms + 7_200_000
    clocks.pc_ahead = 0.0  # the owner turns on automatic time
    clocks.true += 60.0
    assert bot.free() == 850  # the bot that is running
    again = LiveBroker(_kraken_window(cfg, monkeypatch, key), live_cfg, Store(tmp_path / "live.db", 1000))
    assert again.free() == 850  # a new start with the same ledger
    assert bot.free() == 850 and again.free() == 850  # two windows, in turn
    assert key.refused == 0 and key.numbers == sorted(set(key.numbers))
    clocks.true += 7200.0  # once the time has caught up, the clock gives the numbers again
    assert again.free() == 850 and key.last == clocks.ms


def test_a_slow_clock_at_a_start_does_not_lock_the_key_out(cfg, monkeypatch, tmp_path):
    clocks, live_cfg = Clocks(monkeypatch), dataclasses.replace(cfg, mode="live")
    key = KrakenKey(clocks)
    bot = LiveBroker(_kraken_window(cfg, monkeypatch, key), live_cfg, Store(tmp_path / "live.db", 1000))
    assert bot.free() == 850
    clocks.true += 600.0
    clocks.pc_ahead = -7200.0  # the PC comes up with its clock two hours behind
    client = _kraken_window(cfg, monkeypatch, key)
    again = LiveBroker(client, live_cfg, Store(tmp_path / "live.db", 1000))
    assert again.free() == 850  # by the ledger, even before the clocks are compared
    Market(client, live_cfg).clock_error()
    assert again.free() == 850 and key.last == clocks.ms  # and by Kraken's clock after
    assert key.refused == 0

    fresh = _kraken_window(cfg, monkeypatch, key)  # new records, which know no number yet
    Market(fresh, live_cfg).clock_error()
    clocks.true += 1.0
    assert LiveBroker(fresh, live_cfg, Store(tmp_path / "new.db", 1000)).free() == 850
    assert key.refused == 0


def test_a_ledger_that_cannot_be_written_does_not_hold_a_request_back(cfg, monkeypatch, tmp_path, caplog):
    clocks, live_cfg = Clocks(monkeypatch), dataclasses.replace(cfg, mode="live")
    key = KrakenKey(clocks)
    store = Store(tmp_path / "live.db", 1000)
    bot = LiveBroker(_kraken_window(cfg, monkeypatch, key), live_cfg, store)
    store.close()
    assert bot.free() == 850 and key.last == clocks.ms
    assert "Could not save the request number" in caplog.text


def test_two_windows_never_get_the_same_request_number(tmp_path):
    path = tmp_path / "live.db"
    store = Store(path, 1000)
    assert [store.next_nonce(n) for n in (50, 50, 7, 60)] == [50, 51, 52, 60]
    writing, done = threading.Event(), threading.Event()

    def other_window():
        ledger = sqlite3.connect(path)
        ledger.execute("BEGIN IMMEDIATE")  # in the middle of taking number 61
        writing.set()
        done.wait(0.3)
        ledger.execute("INSERT OR REPLACE INTO meta VALUES ('nonce', '61')")
        ledger.commit()
        ledger.close()

    thread = threading.Thread(target=other_window)
    thread.start()
    try:
        assert writing.wait(5)
        number = store.next_nonce(3)
    finally:
        done.set()
        thread.join()
    assert number == 62
    store.close()


def test_check_counts_on_from_the_ledger_like_the_bot(cfg, tmp_path, monkeypatch, capsys):
    """After a fast clock was put right, "check" printed FAIL for the key and every permission."""
    clocks, live_cfg = Clocks(monkeypatch), dataclasses.replace(cfg, mode="live")
    key = KrakenKey(clocks)
    _unused, site = kraken_site(live_cfg)
    client = _kraken_window(cfg, monkeypatch, key, site.replies)
    key.last = clocks.ms + 7_200_000  # the bot ran while the clock was two hours fast
    monkeypatch.setattr(config, "ROOT", tmp_path)
    store = cli.open_store(live_cfg)
    store.set(nonce=key.last)
    store.close()
    code, out = run_check(live_cfg, client, tmp_path, monkeypatch, capsys, spent=200.0)
    assert code == 0 and "FAIL" not in out, out
    assert key.refused == 0 and len(key.numbers) == 5


def test_check_before_the_first_run_creates_no_ledger(cfg, tmp_path, monkeypatch, capsys):
    clocks, live_cfg = Clocks(monkeypatch), dataclasses.replace(cfg, mode="live")
    key = KrakenKey(clocks)
    _unused, site = kraken_site(live_cfg)
    client = _kraken_window(cfg, monkeypatch, key, site.replies)
    code, out = run_check(live_cfg, client, tmp_path, monkeypatch, capsys)
    assert "OK    Reading open orders: allowed" in out and key.refused == 0
    assert not (tmp_path / "data").exists() and client.nonce.store is None


def test_the_first_kraken_number_in_a_ledger_is_above_both_clocks(cfg, monkeypatch):
    """After an update from a version that numbered by the PC clock, which is still fast."""
    clocks = Clocks(monkeypatch)
    client = _kraken_window(cfg, monkeypatch, KrakenKey(clocks))
    clocks.pc_ahead = 3600.0
    used_before = clocks.ms + 3_600_000  # what the key last saw
    store = Store(":memory:", 1000)
    exchange_module.remember_nonces(client, store)
    Market(client, cfg).clock_error()  # the bot now follows the exchange's clock
    first = client.nonce()
    assert first >= used_before
    clocks.pc_ahead = 0.0  # the clock is put right: still upwards, from the ledger
    assert client.nonce() == first + 1
    # A slow clock: the exchange's time is the higher one.
    slow = _kraken_window(cfg, monkeypatch, KrakenKey(clocks))
    clocks.pc_ahead = -3600.0
    exchange_module.remember_nonces(slow, Store(":memory:", 1000))
    Market(slow, cfg).clock_error()
    assert slow.nonce() == clocks.ms
