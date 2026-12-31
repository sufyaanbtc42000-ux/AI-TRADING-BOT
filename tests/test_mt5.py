"""The MetaTrader 5 mode, against a stand-in for the MetaTrader program."""

import dataclasses
import subprocess
import sys

import pytest

from bot import __main__ as cli
from bot import config, mt5 as mt5_module, styles
from bot.mt5 import DRAWDOWN, MAGIC, Mt5Bot, magic
from bot.mt5test import SECONDS
from bot.store import Store
from bot.styles import MODERATE, NITRO, SNIPER, Setup, leave, setup
from bot.telegram import Telegram
from bot.terminal import Account, Answer, Costs, Mt5Error, Position, Symbol

GOLD, CHAT = "XAUUSD.s", "42"


def flat(n=700, price=100.0, step=900):
    return [[i * step, price, price + 1, price - 1, price] for i in range(n)]


class FakeTerminal:
    def __init__(self):
        self.equity, self.real, self.hedging, self.allowed = 10_000.0, False, True, True
        self.names = [GOLD, "BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "EURUSD"]
        self.moves = {"BTCUSD": 0.01, "ETHUSD": -0.08, "SOLUSD": 0.05, "XRPUSD": 0.03}
        self.price = {name: (100.0, 100.1) for name in self.names}
        self.open_positions, self.sent, self.answers, self.outcomes = [], [], [], {}
        self.down, self.login, self.server, self.connected = False, 7, "Broker-Demo", True
        self.locked = self.contest = False
        self.past = []
        self.per_lot = 100.0  # one lot loses this per 1.0 of price
        self.volume_min, self.volume_max = 0.01, 50.0
        self.running = None  # the candle that is still running, where a test cares how far it has come

    def account(self):
        if self.down:
            raise Mt5Error("Cannot reach MetaTrader 5")
        return Account(self.login, self.server, "USD", self.equity, self.equity, self.real,
                       self.hedging, self.allowed, self.connected, locked=self.locked, contest=self.contest)

    def symbols(self):
        return [Symbol(n, True, self.volume_min, 0.01, self.volume_max, 2, 0.01, 10, 1) for n in self.names]

    def watch(self, symbol):
        pass

    def bars(self, symbol, timeframe, count):
        if timeframe == "1h" and count == 25:
            return [[i, 0, 0, 0, 100.0] for i in range(24)] + [[24, 0, 0, 0, 100 * (1 + self.moves[symbol])]]
        return flat()[-count:]

    def forming(self, symbol, timeframe):
        if self.running is not None:
            return self.running or None
        bid = self.price[symbol][0]  # it has only just begun
        return [self.bars(symbol, timeframe, 1)[-1][0] + SECONDS[timeframe], bid, bid, bid, bid]

    def tick(self, symbol):
        return self.price[symbol]

    def positions(self):
        return list(self.open_positions)

    def loss_per_lot(self, symbol, side, price, sl):
        return abs(price - sl) * self.per_lot

    def margin(self, symbol, side, volume, price):
        return volume * 100

    def open(self, symbol, side, volume, price, sl, tp, magic, comment, filling):
        self.sent.append(("open", symbol, side, volume, sl, tp, magic, filling))
        answer = self.answers.pop(0) if self.answers else Answer(10009, "done")
        if answer and answer.code == 10009:
            ticket = 100 + len(self.sent)
            self.open_positions.append(Position(ticket, symbol, side, volume, price, sl, tp, magic, 10**9))
            answer = dataclasses.replace(answer, ticket=ticket)
        return answer

    def shut(self, pos, price, filling):
        self.sent.append(("close", pos.symbol, pos.ticket))
        answer = self.answers.pop(0) if self.answers else Answer(10009, "done")
        if answer and answer.code in (10009, 10010):
            at = next(i for i, p in enumerate(self.open_positions) if p.ticket == pos.ticket)
            left = round(self.open_positions[at].volume - (answer.volume or pos.volume), 8)
            if left > 0:
                self.open_positions[at] = dataclasses.replace(self.open_positions[at], volume=left)
            else:
                del self.open_positions[at]
                self.outcomes[pos.ticket] = (12.5, "closed")
        return answer

    def outcome(self, ticket):
        return self.outcomes.get(ticket)

    def history(self, days):
        return self.past

    def move_stop(self, pos, sl):
        self.sent.append(("stop", pos.ticket, sl))
        at = self.open_positions.index(pos)
        self.open_positions[at] = dataclasses.replace(pos, sl=sl)
        return Answer(10009, "done")

    def most_bars(self):
        return 100_000

    def costs(self, symbol):
        return Costs(0.0005)


class Rig:
    def __init__(self, defaults, monkeypatch, shipped=False):
        if not shipped:  # how the bot works is tested with these two, whatever config.default.toml gives them today
            plain = dataclasses.replace(defaults.mt5, demo_preset="", risk_nitro=0.02)
            defaults = dataclasses.replace(defaults, mt5=plain)
        self.cfg = defaults
        self.terminal = FakeTerminal()
        self.telegram = Telegram("t", CHAT)
        self.said, self.updates = [], []
        self.telegram.send = self.said.append
        self.telegram.call = lambda method, **params: {
            "ok": True, "result": [u for u in self.updates if params["offset"] in (-1, 0) or u["update_id"] >= params["offset"]][-1 if params["offset"] == -1 else 0:]
        }
        self.bot = Mt5Bot(defaults, Store(":memory:", 0.0), self.terminal, self.telegram)
        self.plans = {}  # style name -> Setup, for the newest candle
        monkeypatch.setattr(mt5_module, "setup", lambda style, _bars: self.plans.get(style.name))
        # The single candle that this rig hands out stands for a whole history.
        monkeypatch.setattr(mt5_module, "enough", lambda style, bars: len(bars) == 1 or styles.enough(style, bars))
        self.exits = {}
        monkeypatch.setattr(mt5_module, "leave", lambda style, _b, _side, held: self.exits.get(style.name, ""))
        self.candle = 0
        self.terminal.bars = self.bars

    def bars(self, symbol, timeframe, count):
        if timeframe == "1h" and count == 25:
            return FakeTerminal.bars(self.terminal, symbol, timeframe, count)
        return [[self.candle, 100, 101, 99, 100.0]]

    def tick(self, new_candle=True):
        self.candle += new_candle
        self.bot.tick()

    def type(self, text, chat=CHAT):
        self.updates.append({"update_id": len(self.updates) + 1, "message": {"chat": {"id": int(chat)}, "text": text}})

    def opened(self):
        return [s for s in self.terminal.sent if s[0] == "open"]


@pytest.fixture
def rig(defaults, monkeypatch):
    return Rig(defaults, monkeypatch)


# Styles ---------------------------------------------------------------------


def test_no_style_trades_a_flat_market_or_a_short_history():
    for style in styles.STYLES.values():
        assert setup(style, flat()) is None
        assert setup(style, flat(100)) is None


def test_nitro_follows_a_breakout_in_either_direction():
    up = flat()
    up[-1] = [up[-1][0], 100, 104, 100, 103.5]
    plan = setup(NITRO, up)
    assert plan.side == 1 and plan.target == pytest.approx(plan.stop * 2) and plan.stop > 0
    down = flat()
    down[-1] = [down[-1][0], 100, 100, 96, 96.5]
    assert setup(NITRO, down).side == -1
    inside = flat()
    inside[-1] = [inside[-1][0], 100, 101, 100, 100.9]  # not beyond the earlier highs
    assert setup(NITRO, inside) is None
    # Not before there are as many candles as the averages need to settle.
    few = flat(600)
    few[-1] = [few[-1][0], 100, 104, 100, 103.5]
    assert setup(NITRO, few).side == 1 and setup(NITRO, few[1:]) is None
    assert [styles.needed(s) for s in (NITRO, MODERATE, SNIPER, styles.EMA, styles.SWING)] == [600, 600, 600, 2500, 600]


def trend(n, start, per_bar):
    return [[i * 3600, start + i * per_bar, start + i * per_bar + 1, start + i * per_bar - 1,
             start + (i + 1) * per_bar] for i in range(n)]


def test_moderate_buys_when_the_averages_cross_inside_the_long_trend():
    bars = trend(700, 100, 0.5)  # a long rise ...
    for i in range(640, 690):  # ... a dip that takes the fast average below the slow one ...
        bars[i][4] = bars[i - 1][4] - 1.2
    for i in range(690, 700):
        bars[i][4] = bars[i - 1][4] + 6  # ... and the rise again
    for b in bars:
        b[2], b[3] = b[4] + 1, b[4] - 1
    crossed = [i for i in range(650, 701) if (p := setup(MODERATE, bars[:i])) and p.side == 1]
    assert len(crossed) == 1  # on the candle of the cross only
    plan = setup(MODERATE, bars[: crossed[0]])
    assert plan.target == 0 and plan.stop > 0
    assert leave(MODERATE, bars[: crossed[0]], 1, 3) == ""
    assert leave(MODERATE, bars[: crossed[0]], -1, 3) == "trend ended"


def test_sniper_waits_for_a_pullback_to_end_inside_the_trend():
    bars = trend(700, 100, 0.5)
    for i in range(690, 699):
        bars[i][4] = bars[i - 1][4] - 2.0  # the pullback
    bars[699][4] = bars[698][4] + 9.0  # and its end
    for b in bars:
        b[2], b[3] = b[4] + 1, b[4] - 1
    assert setup(SNIPER, bars[:699]) is None  # still falling
    plan = setup(SNIPER, bars)
    assert plan.side == 1 and plan.target == pytest.approx(plan.stop * 3)
    mirror = [[b[0], 1000 - b[1], 1000 - b[3], 1000 - b[2], 1000 - b[4]] for b in bars]
    assert setup(SNIPER, mirror).side == -1


def test_nitro_gives_up_after_its_time_and_the_others_do_not():
    assert leave(NITRO, flat(), 1, NITRO.max_bars) == "time is up"
    assert leave(NITRO, flat(), 1, NITRO.max_bars - 1) == ""
    assert leave(SNIPER, flat(), 1, 10_000) == ""


# Trading --------------------------------------------------------------------


def test_a_trade_risks_the_share_of_its_style_and_carries_stop_and_target(rig):
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    gold = [s for s in rig.opened() if s[1] == GOLD]
    assert gold == [("open", GOLD, 1, 1.0, 98.1, 104.1, magic(NITRO), 0)]  # 2% of 10,000 / (2.0 * 100)
    said = "\n".join(rig.said)
    assert f"NITRO took a trade: BUY 1 {GOLD}" in said and "risk about 200.00 USD" in said


def test_each_style_has_its_own_share(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 0), "moderate": Setup(-1, 2.0, 0), "sniper": Setup(1, 2.0, 0)}
    rig.tick()
    assert [(s[2], s[3], s[6] - MAGIC) for s in rig.opened()] == [(1, 1.0, 1), (-1, 0.5, 2), (1, 0.25, 3)]
    short = rig.opened()[1]
    assert short[4] == 102.0  # a short sells at the bid, with its stop above


def test_one_candle_never_leads_to_two_orders_even_without_an_answer(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"sniper": Setup(1, 2.0, 6.0)}
    rig.terminal.answers = [None]
    rig.tick()
    assert len(rig.opened()) == 1 and "ACTION NEEDED" in rig.said[-1]
    rig.tick(new_candle=False)
    rig.tick(new_candle=False)
    assert len(rig.opened()) == 1
    rig.tick()  # the next candle may trade again
    assert len(rig.opened()) == 2


def test_a_style_holds_one_trade_per_symbol(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    rig.tick()
    assert len(rig.opened()) == 1


def test_the_top_movers_are_traded_and_the_rest_are_not(rig):
    rig.plans = {"moderate": Setup(1, 2.0, 0)}
    rig.tick()
    assert rig.bot.movers == ["ETHUSD", "SOLUSD", "XRPUSD"]
    assert sorted(s[1] for s in rig.opened()) == ["ETHUSD", "SOLUSD", GOLD, "XRPUSD"]
    assert any("Biggest crypto movers" in s and "ETHUSD -8.0%" in s for s in rig.said)


def test_a_coin_that_left_the_movers_keeps_its_trade_managed_but_gets_no_new_one(rig):
    rig.plans = {"moderate": Setup(1, 2.0, 0)}
    rig.tick()
    rig.terminal.moves["BTCUSD"], rig.bot.movers_at = 0.5, 0.0
    rig.plans, rig.exits = {}, {"moderate": "trend ended"}
    rig.tick()
    assert "XRPUSD" not in rig.bot.movers
    assert ("close", "XRPUSD") in [s[:2] for s in rig.terminal.sent]
    assert any(s.startswith("CLOSED moderate XRPUSD long: +12.50 USD") for s in (rig.tick(False) or rig.said))


def test_switches_from_telegram(rig):
    rig.tick()
    rig.type("/off nitro gold")
    rig.type("/off btcusd")
    rig.plans = {"nitro": Setup(1, 2.0, 4.0), "sniper": Setup(1, 2.0, 6.0)}
    rig.tick()
    assert rig.bot.off("nitro") and rig.bot.off("gold") and rig.bot.off("BTCUSD")
    assert {s[6] for s in rig.opened()} == {magic(SNIPER)} and GOLD not in {s[1] for s in rig.opened()}
    assert any("Styles: nitro OFF, moderate on, sniper on, ema on" in s for s in rig.said)
    rig.type("/on all")
    rig.type("/off crypto")
    rig.tick()
    assert not rig.bot.off("nitro") and not rig.bot.off("gold") and not rig.bot.off("btcusd")
    assert GOLD in {s[1] for s in rig.opened()}


def test_commands_from_another_chat_and_from_before_the_start_are_ignored(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.type("/pause")  # typed while the bot was off
    rig.tick()
    assert rig.bot.store.get("halted") == ""
    rig.type("/pause", chat="666")
    rig.tick()
    assert rig.bot.store.get("halted") == ""
    rig.type("/pause")
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.bot.store.get("halted") == "paused by you" and rig.opened() == []
    rig.type("/resume")
    rig.type("/status")
    rig.type("/frobnicate")
    rig.tick()
    assert rig.opened() and "demo account 7" in "\n".join(rig.said) and "Commands:" in rig.said[-2]


def test_an_unknown_name_switches_nothing(rig):
    rig.tick()
    assert "I do not know dogs" in rig.bot.command("/off nitro dogs")
    assert not rig.bot.off("nitro")


def test_telegram_trouble_does_not_stop_trading(rig):
    rig.telegram.call = lambda *_a, **_k: 1 / 0
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.opened()


def test_daily_loss_limit_and_drawdown_halt(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.tick()
    rig.terminal.equity = 9_690.0  # 3.1% down today
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.opened() == [] and any("Daily loss limit" in s for s in rig.said)
    assert "no new trades today" in rig.bot.command("/resume")
    rig.terminal.equity = 8_400.0
    rig.bot.store.set(loss_day="", day_start="8400.0")
    rig.tick()
    assert rig.bot.store.get("halted") == DRAWDOWN and rig.opened() == []
    assert sum("HALTED" in s for s in rig.said) == 1
    rig.bot.command("/pause")
    assert rig.bot.command("resume") == "New trades are on."
    rig.tick()
    assert rig.opened() and rig.bot.store.get("halted") == ""


def test_open_risk_is_capped_across_all_trades(rig):
    rig.bot.m = dataclasses.replace(rig.cfg.mt5, max_open_risk=0.03)
    rig.plans = {"nitro": Setup(1, 2.0, 0)}
    rig.tick()
    volumes = [s[3] for s in rig.opened()]
    assert volumes == [1.0, 0.5]  # 2%, then the 1% that is left, then nothing
    assert not any("smallest trade" in s for s in rig.said)


def test_skips_that_protect_the_account(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.terminal.price[GOLD] = (100.0, 100.5)  # the spread is a quarter of the stop distance
    rig.tick()
    rig.terminal.price[GOLD] = (101.2, 101.3)  # the price has run more than half the stop already
    rig.tick()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    rig.terminal.volume_min, rig.bot.names = 5.0, {}
    rig.tick()
    assert rig.opened() == [] and "smallest trade the broker allows" in rig.said[-1]
    rig.terminal.volume_min, rig.bot.names, rig.terminal.allowed = 0.01, {}, False
    rig.tick()
    assert rig.opened() == [] and "Algo Trading" in rig.said[-1]


def test_an_account_with_one_position_per_symbol_does_not_stack_styles(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.terminal.hedging = False
    rig.plans = {"nitro": Setup(1, 2.0, 4.0), "sniper": Setup(-1, 2.0, 6.0)}
    rig.tick()
    assert len(rig.opened()) == 1


def test_another_way_of_filling_is_tried_when_the_broker_refuses_the_first(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.terminal.answers = [Answer(10030, "Unsupported filling mode")]
    rig.tick()
    assert [s[7] for s in rig.opened()] == [0, 1] and len(rig.terminal.open_positions) == 1


def test_a_refusal_is_reported_and_someone_elses_trades_are_left_alone(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.terminal.open_positions.append(Position(1, GOLD, 1, 3.0, 90.0, 0.0, 0.0, 0, 5))  # by hand
    rig.plans, rig.exits = {"nitro": Setup(1, 2.0, 4.0)}, {"nitro": "time is up"}
    rig.terminal.answers = [Answer(10019, "No money")]
    rig.tick()
    assert "refused" in rig.said[-1] and "No money" in rig.said[-1]
    rig.plans = {}
    rig.tick()
    assert [p.ticket for p in rig.terminal.open_positions] == [1]
    assert all(s[0] != "close" for s in rig.terminal.sent)


def test_a_trade_that_hit_its_stop_is_reported_once(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"sniper": Setup(1, 2.0, 6.0)}
    rig.tick()
    pos = rig.terminal.open_positions.pop()
    rig.plans = {}
    rig.tick()  # MetaTrader has not booked it yet
    rig.terminal.outcomes[pos.ticket] = (-50.0, "stop-loss")
    rig.tick()
    rig.tick()
    assert [s for s in rig.said if s.startswith("CLOSED")] == [
        f"CLOSED sniper {GOLD} long: -50.00 USD (stop-loss)\nToday so far: -50.00 USD from 1 closed trade"
    ]


def test_an_outage_is_reported_after_five_minutes_and_when_it_ends(rig, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(mt5_module.time, "monotonic", lambda: clock[0])
    rig.terminal.down = True
    rig.bot._outage(Mt5Error("x"))
    assert rig.said == []
    clock[0] += 301
    rig.bot._outage(Mt5Error("x"))
    assert "has not answered" in rig.said[-1]
    rig.terminal.down = False
    rig.tick()
    assert "MetaTrader 5 answers again." in rig.said


# Command line ---------------------------------------------------------------


def test_a_real_account_needs_the_owners_yes(rig, monkeypatch):
    rig.terminal.real = True
    monkeypatch.delenv("I_ACCEPT_LIVE_TRADING_RISK", raising=False)
    with pytest.raises(config.ConfigError, match="REAL account"):
        cli.mt5_account(rig.bot)
    monkeypatch.setenv("I_ACCEPT_LIVE_TRADING_RISK", "yes")
    assert cli.mt5_account(rig.bot).startswith("REAL account 7")
    rig.terminal.real = False
    monkeypatch.delenv("I_ACCEPT_LIVE_TRADING_RISK")
    assert cli.mt5_account(rig.bot).startswith("demo account 7")


def test_without_the_metatrader_package_the_bot_says_what_to_do():
    from bot.terminal import Terminal

    with pytest.raises(Mt5Error, match="setup-mt5.bat"):
        Terminal()


# Found by the review ---------------------------------------------------------


def test_signing_in_to_a_real_account_while_the_bot_runs_stops_new_trades(rig, monkeypatch):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"sniper": Setup(1, 2.0, 6.0)}
    rig.tick()
    assert len(rig.opened()) == 1
    rig.terminal.open_positions.clear()
    rig.terminal.real, rig.terminal.login, rig.terminal.equity = True, 8, 50_000.0
    rig.tick()
    rig.tick()
    assert len(rig.opened()) == 1
    assert sum("REAL account. No new trades" in s for s in rig.said) == 1
    assert any("now signed in to REAL account 8" in s for s in rig.said)
    # The limits of the other account do not carry over.
    assert rig.bot.store.number("day_start") == 50_000.0 and rig.bot.store.number("peak") == 50_000.0
    monkeypatch.setenv("I_ACCEPT_LIVE_TRADING_RISK", "yes")
    rig.tick()
    assert len(rig.opened()) == 2 and rig.opened()[1][3] == 1.25  # 0.5% of 50,000


def test_another_broker_has_its_own_symbols_and_sizes(rig):
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert GOLD in [s[1] for s in rig.opened()]
    rig.terminal.open_positions.clear()
    rig.terminal.sent.clear()
    rig.terminal.login, rig.terminal.server, rig.terminal.volume_min = 8, "Other-Demo", 0.1
    rig.terminal.names = ["XAUUSD", "BTCUSD-X", "ETHUSD-X", "SOLUSD-X"]
    rig.terminal.price = {name: (100.0, 100.1) for name in rig.terminal.names}
    rig.terminal.moves = {"BTCUSD-X": 0.09, "ETHUSD-X": -0.08, "SOLUSD-X": 0.05}
    rig.tick()
    assert [s[1] for s in rig.opened()] == ["XAUUSD", "BTCUSD-X", "ETHUSD-X"]  # as far as the open risk allows
    assert rig.bot.names["XAUUSD"].volume_min == 0.1 and rig.bot.movers == ["BTCUSD-X", "ETHUSD-X", "SOLUSD-X"]


def test_what_was_said_about_one_account_is_said_again_about_the_next(rig):
    rig.terminal.names.remove(GOLD)
    for login in (7, 7, 8):
        rig.terminal.login = login
        rig.bot.movers_at = 0.0
        rig.tick()
    assert sum("offers no symbol named XAUUSD" in s for s in rig.said) == 2


def test_the_brokers_symbols_are_looked_up_again_while_the_bot_runs(rig):
    rig.terminal.names.remove(GOLD)  # not to be traded at the moment
    rig.tick()
    assert "XAUUSD" not in rig.bot.names
    rig.terminal.names = [GOLD, "BTCUSDm", *rig.terminal.names]
    rig.terminal.volume_min = 0.1
    rig.bot.movers_at = 0.0  # four hours later
    rig.tick()
    assert rig.bot.names["XAUUSD"].name == GOLD
    assert rig.bot.names["BTCUSD"].name == "BTCUSD" and rig.bot.names["BTCUSD"].volume_min == 0.1
    whole = rig.terminal.symbols
    rig.terminal.symbols = lambda: [dataclasses.replace(s, tradable=s.name != "BTCUSD") for s in whole()]
    rig.bot.movers_at = 0.0
    rig.tick()
    assert rig.bot.names["BTCUSD"].name == "BTCUSD"  # it does not move to another product for a break


@pytest.mark.parametrize("where", ["bot.tick = stuck", "cli.mt5_account = stuck"])
def test_a_program_that_is_stuck_ends_itself_so_that_it_is_started_again(where):
    code = f"""
import dataclasses, time, types
from bot import __main__ as cli, config, mt5
from bot.store import Store
from bot.telegram import Telegram
stuck = lambda *_: time.sleep(30)
mt5.STUCK_SECONDS = 1
bot = mt5.Mt5Bot(config.load(config.ROOT / "none"), Store(":memory:", 0.0), None, Telegram())
bot.m = dataclasses.replace(bot.m, poll_seconds=0)
cli.setup_logging = cli.keep_running = lambda: None
cli.single_instance = lambda _port: types.SimpleNamespace(close=lambda: None)
cli.Telegram = types.SimpleNamespace(from_env=lambda _prefix: Telegram())
cli.mt5_bot = lambda *_: bot
cli.mt5_account = lambda _: "a demo account"
{where}
cli.cmd_mt5(None, None)
"""
    ended = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20, cwd=config.ROOT)
    assert ended.returncode == 1 and "Timeout" in ended.stderr  # start-mt5.bat starts it again after a 1


def test_a_pause_lasts_until_resume_also_on_another_account(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.bot.command("/pause")
    rig.tick()
    rig.terminal.login = 8
    rig.tick()
    assert rig.opened() == [] and any("New trades stay off until you send /resume" in s for s in rig.said)
    rig.terminal.equity = 8_400.0  # 16% down: a second reason, which belongs to one account
    rig.tick()
    assert rig.bot.store.get("halted") == DRAWDOWN
    rig.terminal.login, rig.terminal.equity = 9, 10_000.0
    rig.tick()
    assert rig.opened() == [] and rig.bot.store.get("halted") == "paused by you"
    rig.bot.store.set(paused="")  # as the version before this one kept it
    rig.terminal.login = 10
    rig.tick()
    assert rig.opened() == [] and rig.bot.store.get("paused") == ""
    rig.terminal.equity = 8_400.0  # and the drawdown limit on top of such a pause
    rig.tick()
    assert rig.bot.store.get("halted") == DRAWDOWN
    rig.terminal.login, rig.terminal.equity = 12, 10_000.0
    rig.tick()
    assert rig.opened() == [] and rig.bot.store.get("halted") == "paused by you"
    rig.bot.command("/pause")
    rig.bot.command("/resume")
    rig.tick()
    assert len(rig.opened()) == 1
    rig.terminal.open_positions.clear()
    rig.terminal.equity = 8_400.0  # a drawdown without a pause ends with the account it was on
    rig.tick()
    assert rig.bot.store.get("halted") == DRAWDOWN and rig.bot.store.get("paused") == ""
    rig.terminal.login, rig.terminal.equity = 11, 10_000.0
    rig.tick()
    assert len(rig.opened()) == 2


def test_a_long_wait_between_rounds_is_not_taken_for_a_hang(rig, monkeypatch):
    def stop(_seconds):
        raise KeyboardInterrupt

    armed = []
    monkeypatch.setattr(mt5_module, "watch_over", armed.append)
    monkeypatch.setattr(mt5_module.time, "sleep", stop)
    rig.bot.m = dataclasses.replace(rig.bot.m, poll_seconds=7200)
    with pytest.raises(KeyboardInterrupt):
        rig.bot.run()
    assert armed == [mt5_module.STUCK_SECONDS + 7200]


def test_another_product_with_a_similar_name_is_not_taken_for_gold(rig):
    def offered(*names):
        rig.terminal.names, rig.bot.names = list(names), {}
        rig.bot._find_symbols()
        gold = rig.bot.names.get("XAUUSD")
        return gold and gold.name

    assert offered("XAUUSD247", "XAUUSD-ECN") == "XAUUSD-ECN"
    assert offered("XAUUSD247", "XAUUSD.s", "XAUUSD") == "XAUUSD"
    assert offered("XAUUSDm", "XAUUSD247") == "XAUUSDm"
    assert offered("XAUUSD247", "XAUUSDX") == "XAUUSDX"
    assert offered("XAUUSD247", "XAUUSD.std") == "XAUUSD.std"
    assert offered("XAUUSD247") is None and "offers no symbol named XAUUSD" in rig.said[-1]


def test_the_movers_wait_until_every_coin_can_be_ranked(rig):
    whole = rig.terminal.bars

    def partly(symbol, timeframe, count):
        if symbol == "ETHUSD" and count == 25:
            return []  # MetaTrader is still fetching its history
        return whole(symbol, timeframe, count)

    rig.terminal.bars = partly
    rig.tick()
    assert rig.bot.movers == [] and not any("Biggest" in s for s in rig.said)
    rig.terminal.bars = whole
    rig.tick()
    assert rig.bot.movers == ["ETHUSD", "SOLUSD", "XRPUSD"]


def test_no_entry_on_a_candle_that_finished_before_the_last_trade_ended(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    rig.tick()  # a new candle with a signal, while the trade is open
    pos = rig.terminal.open_positions.pop()  # stopped out
    rig.terminal.outcomes[pos.ticket] = (-200.0, "stop-loss")
    rig.tick(new_candle=False)
    assert len(rig.opened()) == 1
    rig.tick()
    assert len(rig.opened()) == 2


def test_no_entry_on_a_candle_that_finished_while_the_style_was_switched_off(rig):
    rig.bot.store.set(**{"off:crypto": "1", "off:nitro": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    rig.bot.command("/on nitro")
    rig.tick(new_candle=False)
    assert rig.opened() == []
    rig.tick()
    assert len(rig.opened()) == 1


def test_a_price_that_has_left_the_signal_in_either_direction_is_not_chased(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.terminal.price[GOLD] = (98.7, 98.8)
    rig.tick()
    assert rig.opened() == []


def test_a_refused_first_look_at_telegram_does_not_replay_old_commands(rig):
    rig.type("/pause")  # typed while the bot was off
    answer = rig.telegram.call
    rig.telegram.call = lambda *_a, **_k: {"ok": False, "error_code": 409}
    rig.tick()
    rig.telegram.call = answer
    rig.tick()
    rig.tick()
    assert rig.bot.store.get("halted") == ""


def test_ordinary_chat_is_not_a_command(rig):
    rig.tick()
    rig.type("pause")
    rig.type("resume the film later")
    rig.tick()
    assert rig.bot.store.get("halted") == mt5_module.PAUSED and not any("Commands:" in s for s in rig.said)
    rig.type("resume")
    rig.tick()
    assert rig.bot.store.get("halted") == ""


def test_a_lost_connection_is_not_blamed_on_the_algo_trading_button(rig, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(mt5_module.time, "monotonic", lambda: clock[0])
    rig.terminal.connected = False
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.opened() == [] and not any("connection" in s for s in rig.said)  # a short drop is not worth a message
    for _ in range(3):
        clock[0] += 200
        rig.tick()
    assert sum("no connection to the broker for 5 minutes" in s for s in rig.said) == 1 and rig.opened() == []
    # It says where to look, and what to do when the broker no longer takes the account.
    told = next(s for s in rig.said if "no connection to the broker for 5 minutes" in s)
    assert '"No connection"' in told and '"Invalid account"' in told and "File, Login to Trade Account" in told
    rig.terminal.connected = True
    rig.tick()
    assert sum("connected to the broker again, after 10 minutes" in s for s in rig.said) == 1
    assert not any("Algo Trading" in s for s in rig.said)


def test_a_fault_after_the_account_answered_is_still_an_outage(rig, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(mt5_module.time, "monotonic", lambda: clock[0])

    def broken():
        raise Mt5Error("Could not read the open positions")

    rig.terminal.positions = broken
    for _ in range(3):
        try:
            rig.tick()
        except Mt5Error as e:
            rig.bot._outage(e)
        clock[0] += 200
    assert sum("has not answered" in s for s in rig.said) == 1


# Who trades, who looks, and asking first ---------------------------------------


def test_status_says_which_style_holds_what_and_which_is_looking(rig):
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.bot.store.set(**{"off:crypto": "1", "off:sniper": "1"})
    rig.tick()
    said = rig.bot.status()
    assert f"NITRO (15m candles): holds {GOLD} long 1 from 100.1, stop 98.1" in said
    assert f"MODERATE (1h candles): looking for a trade on {GOLD}" in said
    assert "SNIPER (4h candles): not looking: switched off" in said
    assert f"NITRO (15m candles): holds {GOLD} long 1 from 100.1, stop 98.1; not on ETHUSD, SOLUSD, XRPUSD (switched off)" in said
    rig.bot.command("/on crypto")
    assert f"MODERATE (1h candles): looking for a trade on {GOLD}, ETHUSD, SOLUSD, XRPUSD" in rig.bot.status()
    assert "NITRO (15m candles): holds" in rig.bot.status() and "; looking for a trade on ETHUSD" in rig.bot.status()


def test_a_setup_that_nearly_fits_is_put_to_the_owner_and_taken_on_a_yes(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"moderate": Setup(-1, 2.0, 0, "the price is on the wrong side of the 200-candle average")}
    rig.tick()
    assert rig.opened() == []
    asked = rig.said[-1]
    assert asked.startswith(f"MODERATE asks: SELL SHORT 0.5 {GOLD} at about 100?")
    assert "wrong side of the 200-candle average" in asked and "/yes 1" in asked and "risk about 100.00 USD" in asked
    assert "question 1" in rig.bot.status()
    rig.tick(new_candle=False)
    assert rig.opened() == [] and sum("asks" in s for s in rig.said) == 1  # asked once
    rig.type("/yes 1")
    rig.tick(new_candle=False)
    assert len(rig.opened()) == 1 and rig.opened()[0][3] == 0.5
    assert any("MODERATE took a trade with your yes" in s for s in rig.said)
    assert "no open question" in rig.bot.command("/yes 1")  # a second yes buys nothing more
    assert len(rig.opened()) == 1


def test_no_and_silence_leave_the_setup(rig, monkeypatch):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "the breakout goes against the 50-candle average")}
    rig.tick()
    assert "Left it" in rig.bot.command("/no")  # the only open question needs no number
    assert rig.bot.questions == {} and rig.opened() == []
    rig.tick()
    clock = [mt5_module.time.monotonic() + 601]
    monkeypatch.setattr(mt5_module.time, "monotonic", lambda: clock[0])
    assert "lapsed" in rig.bot.command("/yes 2") and rig.opened() == []


def test_a_yes_does_not_override_the_account_limits_or_a_newer_candle(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "the breakout goes against the 50-candle average")}
    rig.tick()
    rig.bot.store.set(halted="paused by you")
    assert "Not taken" in rig.bot.command("/yes 1") and "paused by you" in rig.said[-1] + rig.bot.command("/status")
    rig.bot.store.set(halted="")
    rig.tick()  # asks again, about the new candle
    rig.candle += 1  # and another candle finishes before the answer
    assert "a new candle has finished since" in rig.bot.command("/yes 2")
    rig.tick(new_candle=False)
    rig.terminal.price[GOLD] = (103.0, 103.1)  # the price ran away
    assert "no longer where the signal was" in rig.bot.command("/yes 3")
    rig.terminal.price[GOLD] = (100.95, 101.5)  # rules broken that the question did not name
    said = rig.bot.command("/yes 3")
    assert "since you were asked, the price has already moved 75%" in said and "the spread is wide" in said
    rig.terminal.price[GOLD] = (100.0, 100.1)
    rig.terminal.down = True
    assert "send /yes 3 again" in rig.bot.command("/yes 3")
    rig.terminal.down = False
    rig.terminal.login = 8  # MetaTrader was signed in to another account
    assert "another account" in rig.bot.command("/yes 3") and rig.bot.questions == {}
    assert rig.opened() == []


def test_a_yes_after_a_refusal_that_passed_still_works_once(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.tick()
    rig.terminal.price[GOLD] = (103.0, 103.1)
    assert "again until it lapses" in rig.bot.command("/yes 1")
    rig.terminal.price[GOLD] = (100.0, 100.1)
    assert "Taking it" in rig.bot.command("/yes 1")
    assert "no open question" in rig.bot.command("/yes 1") and len(rig.opened()) == 1


def test_a_yes_meets_a_loss_limit_reached_since_the_last_round(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.tick()
    rig.terminal.equity = 9_600.0
    assert "daily loss limit" in rig.bot.command("/yes 1") and rig.opened() == []


def test_status_does_not_say_looking_where_a_style_cannot_trade(rig):
    rig.terminal.hedging = False
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert f"MODERATE (1h candles): not on {GOLD} (another trade is open there)" in rig.bot.status()
    rig.terminal.allowed = False
    rig.tick(new_candle=False)
    assert 'SNIPER (4h candles): not looking: the "Algo Trading" button in MetaTrader is off' in rig.bot.status()
    rig.terminal.allowed, rig.terminal.connected = True, False
    rig.tick(new_candle=False)
    assert "SNIPER (4h candles): not looking: MetaTrader has no connection to the broker" in rig.bot.status()
    rig.terminal.allowed = False  # both: the connection comes first, as nothing else can be put right without it
    rig.tick(new_candle=False)
    assert "SNIPER (4h candles): not looking: MetaTrader has no connection to the broker" in rig.bot.status()


def test_an_account_that_no_program_may_trade_on_is_told_from_the_button(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.tick()
    assert cli.algo_button(rig.terminal.account()) == "on"  # what mt5-check prints
    rig.terminal.allowed = False
    assert cli.algo_button(rig.terminal.account()) == "OFF - turn it on in MetaTrader 5"
    rig.terminal.locked = True
    assert cli.algo_button(rig.terminal.account()).startswith("on, but no program may trade on this account (a read")
    rig.terminal.allowed, rig.terminal.locked = True, False
    button = ('MetaTrader 5 does not let the bot trade. Turn on the "Algo Trading" button in its toolbar. Open '
              "trades keep their stop-loss.")
    locked = ('MetaTrader 5 does not let the bot trade on this account, although its "Algo Trading" button is on. '
              "It may be signed in with the read-only (investor) password, or the broker may not allow programs to "
              "trade there. Open trades keep their stop-loss.")
    rig.terminal.allowed, rig.terminal.locked = False, True  # the button is on, and the account says no
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.opened() == [] and rig.said[-1] == locked
    assert "SNIPER (4h candles): not looking: no program may trade on this account" in rig.bot.status()
    why = rig.bot.command("/why")
    assert "1 setup: no program may trade on this account (1)" in why and 'Turn on the "Algo Trading" button' not in why
    assert 'The "Algo Trading" button is on, and still MetaTrader lets no program trade on this account.' in why
    rig.terminal.locked = False  # now it is the button: that is news, although the other was said a moment ago
    rig.tick()
    assert rig.opened() == [] and rig.said[-1] == button
    why = rig.bot.command("/why")
    assert "2 setups: no program may trade on this account (1), MetaTrader did not let the bot trade (1)" in why
    assert 'Turn on the "Algo Trading" button in MetaTrader 5.' in why
    rig.tick()
    rig.terminal.locked = True
    rig.tick()
    assert [s for s in rig.said if s in (button, locked)] == [locked, button]  # each of them once
    rig.terminal.allowed, rig.terminal.locked = True, False  # once it may trade again, either is news again
    rig.plans = {}
    rig.tick()
    rig.terminal.allowed, rig.terminal.locked = False, True
    rig.tick()
    assert [s for s in rig.said if s in (button, locked)] == [locked, button, locked]
    # A setup that came while the line to the broker was down is counted as that, with its own advice.
    rig.terminal.allowed, rig.terminal.locked, rig.terminal.connected = True, False, False
    rig.bot.command("/why new")
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    why = rig.bot.command("/why")
    assert rig.opened() == [] and "1 setup: MetaTrader had no connection to the broker (1)" in why
    assert "The line to the broker was down when the setup came." in why
    assert "Algo Trading" not in why.split("Right now:")[0]


def test_small_breaches_of_the_entry_rules_are_asked_about(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.terminal.price[GOLD] = (100.0, 100.5)  # spread 25% of the stop: the limit is 20%, asked up to 30%
    rig.tick()
    assert "the spread is wide (25% of the stop distance)" in rig.said[-1] and rig.opened() == []
    rig.terminal.price[GOLD] = (101.1, 101.2)  # moved 60% of the stop: the limit is 50%, asked up to 75%
    rig.tick()
    assert "already moved 60% of the stop distance" in rig.said[-1]
    rig.terminal.price[GOLD] = (100.0, 100.1)
    rig.terminal.volume_min, rig.bot.names = 1.3, {}  # the smallest trade risks 260, the style may 200
    rig.tick()
    assert "the smallest trade the broker allows risks 260.00 USD, more than the 200.00" in rig.said[-1]
    rig.bot.command("/yes 3")
    assert [s[3] for s in rig.opened()] == [1.3]


def test_asking_can_be_switched_off(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    assert "nearly fit: OFF" in rig.bot.command("/off ask")
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "the breakout goes against the 50-candle average")}
    rig.tick()
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.terminal.price[GOLD] = (100.0, 100.5)
    rig.tick()
    assert rig.opened() == [] and rig.bot.questions == {} and not any("asks" in s for s in rig.said)
    rig.terminal.price[GOLD] = (100.0, 100.1)
    rig.terminal.volume_min, rig.bot.names = 1.3, {}
    rig.tick()
    assert "NITRO skipped a signal on" in rig.said[-1] and "smallest trade" in rig.said[-1]
    rig.bot.command("/on all")
    assert rig.bot.off("ask")  # "all" is about what is traded


def test_the_styles_mark_a_setup_that_breaks_one_rule():
    against = flat()
    for b in against[-30:-1]:
        b[1], b[2], b[3], b[4] = 90.0, 91.0, 89.0, 90.0  # the 50-candle average is still near 93
    against[-1] = [against[-1][0], 90.0, 93.5, 90.0, 92.9]  # a breakout upwards, just below it
    nitro = setup(NITRO, against)
    assert nitro.side == 1 and nitro.doubt == "the breakout is just on the wrong side of the 50-candle average"
    against[-1] = [against[-1][0], 90.0, 92.0, 90.0, 91.5]  # far below it: no setup at all
    assert setup(NITRO, against) is None
    clean = flat()
    clean[-1] = [clean[-1][0], 100, 104, 100, 103.5]
    assert setup(NITRO, clean).doubt == ""


# The EMA style ----------------------------------------------------------------


def _trend(up=True, n=3000):
    """A long slide, then a rise that lifts the price over every line one after another."""
    bars, price = [], 200.0
    for i in range(n):
        price += -0.02 if i < n - 300 else 0.12
        p = price if up else 400.0 - price
        bars.append([i * 3600, p, p + 0.5, p - 0.5, p])
    return bars


def test_the_ema_style_trades_the_candle_on_which_all_five_lines_come_into_line():
    for up in (True, False):
        bars, found = _trend(up), []
        for end in range(2500, len(bars) + 1):
            plan = setup(styles.EMA, bars[:end])
            if plan:
                found.append((end, plan))
        # Asked once when only the 987 EMA is still in the way, then one clean signal.
        assert [bool(p.doubt) for _e, p in found] == [True, False]
        assert "golden 987 EMA" in found[0][1].doubt
        end, plan = found[1]
        assert plan.side == (1 if up else -1) and plan.target == 0 and plan.stop > 0
        closes, lines = styles._ema_lines(bars[:end])
        assert all((closes[-1] - line[-1]) * plan.side > 0 for line in (lines[3], lines[4]))  # 233 and 987
        assert leave(styles.EMA, bars[:end], plan.side, 5) == ""
    assert setup(styles.EMA, _trend()[:2499]) is None  # too few candles for the 987 EMA


def test_the_ema_style_leaves_when_the_55_changes_colour():
    bars = _trend()
    for i in range(3):
        p = bars[-1][4] - 8.0
        bars.append([bars[-1][0] + 3600, p, p + 0.5, p - 0.5, p])
    assert leave(styles.EMA, bars, 1, 5) == "the 55 EMA changed colour"


def test_the_ema_style_keeps_to_gold_and_btc_whatever_the_movers_are(rig):
    rig.plans = {"ema": Setup(1, 2.0, 0)}
    rig.tick()
    assert "BTCUSD" not in rig.bot.movers
    assert sorted(s[1] for s in rig.opened()) == ["BTCUSD", GOLD]
    assert all(s[3] == 0.5 for s in rig.opened())  # 1% of 10,000 over a 2.0 stop
    assert f"EMA took a trade: BUY 0.5 {GOLD}" in "\n".join(rig.said)
    said = rig.bot.status()
    assert "EMA (1h candles): holds" in said and "ETHUSD" not in said.split("EMA (1h")[1].split("\n")[0]
    assert rig.terminal.open_positions[0].magic == MAGIC + 4
    rig.bot.command("/off ema")
    assert "EMA (1h candles): holds" in rig.bot.status() and "Styles: nitro on, moderate on, sniper on, ema OFF" in rig.bot.status()


def test_the_ema_style_finds_btc_even_when_it_is_not_on_the_movers_list(rig):
    rig.bot.cfg = dataclasses.replace(rig.bot.cfg, mt5=dataclasses.replace(rig.bot.cfg.mt5, crypto=["ETHUSD"]))
    rig.bot.m = rig.bot.cfg.mt5
    rig.plans = {"ema": Setup(-1, 2.0, 0)}
    rig.tick()
    assert sorted(s[1] for s in rig.opened()) == ["BTCUSD", GOLD]


def test_the_ema_style_says_so_when_metatrader_has_too_few_candles(rig, monkeypatch):
    monkeypatch.setattr(mt5_module, "enough", lambda style, bars: style.name != "ema")
    rig.bars = rig.terminal.bars = lambda symbol, tf, count: (
        FakeTerminal.bars(rig.terminal, symbol, tf, count) if count == 25 else [[rig.candle, 100, 101, 99, 100.0]] * 2
    )
    rig.plans = {"ema": Setup(1, 2.0, 0)}
    rig.tick()
    assert rig.opened() == [] and sum("EMA cannot trade" in s for s in rig.said) == 2
    monkeypatch.setattr(mt5_module, "enough", lambda style, bars: True)
    rig.tick(new_candle=False)  # the same candle still counts once the history is there
    assert len(rig.opened()) == 2


def test_the_ema_style_goes_first_and_reads_only_its_own_symbols(rig):
    asked = []
    whole = rig.terminal.bars
    rig.terminal.bars = lambda s, tf, n: asked.append((s, n)) or whole(s, tf, n)
    rig.plans = {"ema": Setup(1, 2.0, 0), "nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert {s for s, n in asked if n == 3000} == {GOLD, "BTCUSD"}
    assert [s[6] - MAGIC for s in rig.opened() if s[1] == GOLD] == [4, 1]


def test_the_ema_exits_work_with_a_short_history():
    bars = _trend()[-700:]
    for _ in range(3):
        p = bars[-1][4] - 8.0
        bars.append([bars[-1][0] + 3600, p, p + 0.5, p - 0.5, p])
    assert leave(styles.EMA, bars, 1, 5) == "the 55 EMA changed colour"


def test_one_candle_against_the_trend_does_not_change_the_55s_colour():
    bars = _trend()
    p = bars[-1][4] - 5.0  # one close below the 55 EMA
    bars.append([bars[-1][0] + 3600, p, p + 0.5, p - 0.5, p])
    _closes, lines = styles._ema_lines(bars)
    assert lines[1][-1] < lines[1][-2]  # it dipped for one candle
    assert leave(styles.EMA, bars, 1, 5) == ""


def test_the_metatrader_bot_has_its_own_autostart(tmp_path, monkeypatch, capsys):
    from bot import windows

    monkeypatch.setattr(windows.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(windows, "startup_line", lambda path: f"@{path}".encode())
    monkeypatch.setattr(windows, "STARTUP_FILE", "ai-trading-bot.bat")
    (tmp_path / "start-mt5.bat").write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.sys, "argv", ["bot", "autostart", "mt5"])
    cli.main()
    assert (tmp_path / "ai-trading-bot-mt5.bat").read_bytes() == f"@{tmp_path / 'start-mt5.bat'}".encode()
    assert not (tmp_path / "ai-trading-bot.bat").exists()
    lines = (config.ROOT / "autostart-mt5.bat").read_text().splitlines()
    assert lines[lines.index(":off") + 1] == (
        'del "%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\ai-trading-bot-mt5.bat" 2>nul'
    )


def test_the_window_shows_a_scan_now_and_then(rig, monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr(mt5_module.time, "monotonic", lambda: clock[0])
    with caplog.at_level("INFO", logger="bot"):
        rig.tick()
        rig.tick()
        clock[0] += 601
        rig.tick()
    scans = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Scan done.")]
    assert len(scans) == 2 and "NITRO (15m candles): looking for a trade on" in scans[0]
    assert "Styles:" not in scans[0]
