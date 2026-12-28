"""What the owner sets and asks from Telegram: sizes for gold, risk limits, the trailing stop,
why the bot did or did not trade, the big picture and the news."""

import dataclasses
import json
import sys
import time
import types
from datetime import datetime

import pytest
from test_judge import BAD, BETTER, GOOD, Market, lesson, teach
from test_mt5 import CHAT, GOLD, FakeTerminal, Rig, trend

from bot import config, mt5 as mt5_module, mt5test, news as news_module, styles
from bot.mt5 import MAGIC, MENU, Mt5Bot, magic
from bot.news import Event, News
from bot.settings import AGGRESSIVE, SETTINGS
from bot.styles import MODERATE, SWING, Setup, leave, long_views, setup
from bot.telegram import Message, Telegram
from bot.terminal import TIMEFRAMES, Account, Answer, Closed, Mt5Error, Position, Terminal

RISING = [[i, 0, 0, 0, 100.0 + i * 0.1] for i in range(300)]  # longer candles that show a trend upwards


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(mt5_module, "MOMENT", 0)
    monkeypatch.setattr(mt5test, "PAUSE", 0)


@pytest.fixture
def rig(defaults, monkeypatch):
    made = Rig(defaults, monkeypatch)
    made.bot.store.set(**{"off:crypto": "1"})  # gold alone, unless a test says otherwise
    return made


def took(rig):
    return [s for s in rig.said if "took a trade" in s]


def press(rig, data, message_id=77, chat=CHAT):
    rig.updates.append({"update_id": len(rig.updates) + 1, "callback_query": {
        "id": "1", "data": data, "message": {"chat": {"id": int(chat)}, "message_id": message_id}}})


def upwards(rig):
    """Let the longer candles show a trend upwards, whatever else is asked for."""
    whole = rig.terminal.bars
    rig.terminal.bars = lambda s, tf, n: RISING if n == mt5test.HIGHER_BARS else whole(s, tf, n)


# Settings ----------------------------------------------------------------------


def test_a_setting_is_read_as_the_owner_types_it(rig):
    s = rig.bot.s
    assert s.read("gold_lots", "0.1") == 0.1 and s.read("gold_lots", "0,15") == 0.15 and s.read("gold_lots", "0") == 0
    assert s.read("max_trade_risk", "5%") == s.read("max_trade_risk", "5") == s.read("max_trade_risk", "0.05") == 0.05
    assert s.read("max_trade_risk", "20") == 0.2 and s.read("max_trade_risk", "0.5%") == 0.005
    assert s.read("trail_always", "on") == 1 and s.read("trail_always", " OFF ") == 0
    wrong = (("gold_lots", "11"), ("gold_lots", "0.001"), ("gold_lots", "-1"), ("max_trade_risk", "25%"),
             ("max_trade_risk", "0.1%"), ("max_trade_risk", "lots"), ("trail_always", "maybe"), ("max_drawdown", "nan"))
    for name, text in wrong:
        with pytest.raises(ValueError):
            s.read(name, text)
    with pytest.raises(ValueError, match="between 0.5% and 20%"):
        s.read("max_trade_risk", "0.3")
    with pytest.raises(ValueError, match="between 0.01 and 10.00"):
        s.read("gold_lots", "12")
    assert [s.show("gold_lots", v) for v in (0, 0.1)] == ["sized by risk", "0.10"] and s.show("gold_lots_strong", 0) == "the same"
    assert s.show("max_trade_risk", 0.025) == "2.5%" and [s.show("trail_always", v) for v in (0, 1)] == ["off", "on"]


def test_settings_start_as_config_has_them_and_go_back_to_it(rig, defaults):
    s = rig.bot.s
    assert s.get("max_open_risk") == 0.06 and s.get("daily_loss_limit") == 0.03 and s.changed() == {}
    assert s.get("max_trade_risk") == 0.05 and s.get("gold_lots") == 0 and not s.on("trail_always")
    s.set("max_open_risk", 0.15)
    s.set("gold_lots", 0.1)
    s.set("trail_always", 1.0)
    assert s.changed() == {"gold_lots": 0.1, "max_open_risk": 0.15, "trail_always": 1.0} and s.on("trail_always")
    s.set("max_open_risk", 0.06)  # what config.toml says is not kept as a change
    assert "max_open_risk" not in s.changed() and rig.bot.store.get("set:max_open_risk") == ""
    rig.bot.store.set(**{"set:max_trade_risk": "a lot", "set:max_drawdown": "7"})  # nothing a setting can be
    assert s.get("max_trade_risk") == 0.05 and s.get("max_drawdown") == 0.15
    # config.toml is looked up when asked, so that it counts as soon as the bot has it.
    rig.bot.m = dataclasses.replace(defaults.mt5, max_trade_risk=0.02, gold_lots=0.3, trail_always=True)
    rig.bot.store.set(**{"set:trail_always": ""})
    assert s.get("max_trade_risk") == 0.02 and s.get("gold_lots") == 0.1 and s.on("trail_always")
    assert s.reset() == {"gold_lots": 0.1} and s.changed() == {} and s.get("gold_lots") == 0.3


def test_new_settings_in_config_are_checked(tmp_path):
    def load(text):
        path = tmp_path / "config.toml"
        path.write_text(f"[mt5]\n{text}\n")
        return config.load(path).mt5

    assert load("gold_lots = 0.1\ntrail_always = true").trail_always is True
    assert load("gold_lots = 0.1").gold_lots == 0.1 and load("").news_minutes == 30 and load("").risk_swing == 0.01
    for text, wrong in (("trail_always = 1", "trail_always must be true or false"), ("gold_lots = 11", "gold_lots"),
                        ("gold_lots_strong = -1", "gold_lots"), ("max_trade_risk = 0.3", "max_trade_risk"),
                        ("max_trade_risk = 0", "max_trade_risk"), ("news_minutes = 500", "news_minutes"),
                        ("news_minutes = 1.5", "news_minutes must be a whole number"), ("risk_swing = 0.2", "each risk")):
        with pytest.raises(config.ConfigError, match=wrong):
            load(text)


def test_settings_are_changed_with_buttons_and_a_yes_where_more_can_be_lost(rig):
    rig.tick()
    panel = rig.bot.command("/settings")
    assert "All are as in config.toml." in panel and len(panel.buttons) == len(SETTINGS) + 3
    assert panel.buttons[0] == [("Gold lots: sized by risk", "~set gold_lots")]
    assert panel.buttons[2] == [("Most one trade may lose: 5%", "~set max_trade_risk")]
    one = rig.bot.command("/set max_trade_risk")
    assert one.startswith("Most one trade may lose: 5% (500.00 USD now)\nNo single trade may lose more")
    assert one.buttons == [[("2%", "~set max_trade_risk 0.02"), ("* 5%", "~set max_trade_risk 0.05"),
                            ("10%", "~set max_trade_risk 0.1")], [("« Settings", "~settings")]]
    ask = rig.bot.command("/set max_trade_risk 0.1")
    assert "from 5% to 10% (1,000.00 USD now)" in ask and rig.bot.s.get("max_trade_risk") == 0.05
    assert ask.buttons == [[("Yes, change it", "~set max_trade_risk 0.1 yes"), ("No", "~settings")]]
    assert rig.bot.command("/set max_trade_risk 0.1 no").buttons == ask.buttons and rig.bot.s.changed() == {}
    done = rig.bot.command("/set max_trade_risk 0.1 yes")
    assert rig.bot.s.get("max_trade_risk") == 0.1 and done.startswith("Most one trade may lose is now: 10%.")
    assert "Changed from here: most one trade may lose." in done
    assert done.buttons[2] == [("Most one trade may lose: 10%", "~set max_trade_risk")]
    lower = rig.bot.command("/set max_trade_risk 2%")  # less to lose needs no yes
    assert rig.bot.s.get("max_trade_risk") == 0.02 and lower.startswith("Most one trade may lose is now: 2%.")
    assert rig.bot.command("/set trail_always on").startswith("Trailing stop on every trade is now: on.")
    assert rig.bot.command("/set trail_always").buttons[0] == [("off", "~set trail_always 0"), ("* on", "~set trail_always 1")]
    assert rig.bot.command("/set lots 1").startswith("I do not know the setting lots.")
    refused = rig.bot.command("/set max_trade_risk 50%")
    assert refused.startswith("Most one trade may lose was not changed: it must be between 0.5% and 20%.")
    assert rig.bot.s.get("max_trade_risk") == 0.02 and rig.bot.command("/set").startswith("Settings. Press one")
    assert "Set from Telegram: most one trade may lose 2%, trailing stop on every trade on" in rig.bot.status()
    assert "Set from Telegram" not in rig.bot.status(switches=False)


def test_aggressive_gold_is_shown_first_and_switched_on_with_a_yes(rig):
    rig.tick()
    shown = rig.bot.command("/mode aggressive")
    assert rig.bot.s.changed() == {} and "  Gold lots: 0.10\n  Gold lots for a strong case: 0.15\n" in shown
    assert "  Most all open trades may lose: 15% (1,500.00 USD now)" in shown and "REAL" not in shown
    assert shown.buttons == [[("Yes, switch it on", "~mode aggressive yes"), ("No", "~settings")]]
    on = rig.bot.command("/mode aggressive yes")
    assert rig.bot.s.changed() == {k: v for k, v in AGGRESSIVE.items() if k != "max_trade_risk"}
    assert rig.bot.s.on("trail_always") and (rig.bot.s.get("gold_lots"), rig.bot.s.get("gold_lots_strong")) == (0.10, 0.15)
    assert on.startswith(f"Aggressive gold is on.\nWhat a trade on {GOLD} would be right now")
    assert on.buttons[0] == [("Gold lots: 0.10", "~set gold_lots")]
    back = rig.bot.command("/mode config")
    assert rig.bot.s.changed() == {} and back.startswith("All settings are as in config.toml again.")
    assert rig.bot.command("/mode config").startswith("Settings.") and rig.bot.command("/mode").startswith("Settings.")
    rig.terminal.real = True
    rig.tick(new_candle=False)
    assert "This is a REAL account." in rig.bot.command("/mode aggressive")


def test_what_was_set_for_one_account_is_not_carried_to_the_next(rig):
    rig.tick()
    rig.bot.s.set("gold_lots", 0.1)
    rig.bot.s.set("max_drawdown", 0.4)
    rig.terminal.login = 8
    rig.tick()
    assert rig.bot.s.changed() == {}
    assert any("back to those in config.toml" in s and "gold lots, stop altogether after falling" in s for s in rig.said)
    rig.terminal.login = 9
    rig.said.clear()
    rig.tick()
    assert not any("back to those in config.toml" in s for s in rig.said)  # nothing was changed this time


def test_the_limits_count_as_the_owner_set_them(rig):
    rig.tick()
    rig.bot.s.set("daily_loss_limit", 0.10)
    rig.bot.s.set("max_drawdown", 0.40)
    rig.terminal.equity = 9_100.0  # 9% down: over config.toml's 3%, under the owner's 10%
    rig.tick()
    assert rig.bot.store.get("loss_day") == "" and rig.bot.store.get("halted") == ""
    rig.terminal.equity = 8_900.0
    rig.tick()
    assert rig.bot.store.get("loss_day") != "" and rig.bot.store.get("halted") == ""
    rig.terminal.equity = 8_000.0  # 20% below its peak: over config.toml's 15%, under the owner's 40%
    rig.tick()
    assert rig.bot.store.get("halted") == ""
    rig.terminal.equity = 5_900.0
    rig.tick()
    assert rig.bot.store.get("halted") == mt5_module.DRAWDOWN


def test_open_trades_may_carry_what_the_owner_set(rig):
    rig.bot.s.set("gold_lots", 2.5)  # 500 at the stop-loss: all that one trade may lose
    rig.plans = {"nitro": Setup(1, 2.0, 4.0), "moderate": Setup(1, 2.0, 0)}
    rig.tick()
    assert [s[3] for s in rig.opened()] == [2.5, 0.5]  # config.toml's 6% leaves 100 for the second
    assert "and the limit for all open trades leaves 100.00, so it is 0.5" in took(rig)[1]
    rig.terminal.open_positions.clear()
    rig.bot.s.set("max_open_risk", 0.15)
    rig.tick()
    assert [s[3] for s in rig.opened()][2:] == [2.5, 2.5]


# Sizes ---------------------------------------------------------------------------


def test_gold_takes_the_size_the_owner_set(rig):
    rig.bot.s.set("gold_lots", 0.10)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert [s[3] for s in rig.opened()] == [0.1]
    assert took(rig)[0].startswith(f"NITRO took a trade: BUY 0.1 {GOLD} at about 100.1\nStop-loss 98.1, target 104.1, "
                                   "risk about 20.00 USD (0.2% of the account)")
    assert "would risk" not in took(rig)[0] and "bigger size" not in took(rig)[0]


def test_a_size_that_could_lose_too_much_is_cut(rig):
    rig.bot.s.set("gold_lots", 5.0)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert [s[3] for s in rig.opened()] == [2.5]  # 5% of 10,000 is 500, and a lot loses 200
    assert ("risk about 500.00 USD (5.0% of the account)\n5 lots would risk 1,000.00 USD, and one trade may lose at "
            "most 500.00, so it is 2.5.") in took(rig)[0]
    # What the open trades may lose together bounds it too.
    rig.terminal.open_positions.clear()
    rig.bot.s.set("max_trade_risk", 0.10)
    rig.tick()
    assert [s[3] for s in rig.opened()] == [2.5, 3.0]
    assert "5 lots would risk 1,000.00 USD, and the limit for all open trades leaves 600.00, so it is 3." in took(rig)[1]


def test_a_size_is_brought_to_what_the_broker_trades(rig):
    rig.bot.s.set("gold_lots", 0.157)  # the broker trades hundredths of a lot
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert [s[3] for s in rig.opened()] == [0.15]


def test_a_size_below_the_brokers_smallest_is_put_to_the_owner(rig):
    rig.bot.s.set("gold_lots", 0.01)
    rig.terminal.volume_min = 0.05
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.opened() == [] and rig.said[-1].startswith(f"NITRO asks: BUY 0.05 {GOLD} at about 100.1?")
    assert "It asks because the smallest trade the broker allows is 0.05 lots, more than the 0.01 you set." in rig.said[-1]
    rig.bot.command("/yes 1")
    assert [s[3] for s in rig.opened()] == [0.05]
    rig.terminal.open_positions.clear()
    rig.bot.command("/off ask")
    rig.tick()
    assert len(rig.opened()) == 1 and rig.said[-1].startswith(f"NITRO skipped a signal on {GOLD}: the smallest trade the broker")
    assert rig.bot.tally["nitro"]["ends"]["it nearly fitted, and asking is switched off"] == 1


def test_gold_is_left_when_even_the_smallest_size_could_lose_too_much(rig):
    rig.bot.s.set("gold_lots", 0.10)
    rig.terminal.volume_min = 3.0
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.opened() == [] and rig.bot.questions == {}
    assert (f"NITRO skipped a signal on {GOLD}: the smallest trade the broker allows would risk 600.00 USD, and one "
            "trade may lose at most 500.00. /sizes") in rig.said[-1]
    assert rig.bot.tally["nitro"]["ends"] == {"the smallest trade the broker allows would risk too much": 1}
    rig.terminal.volume_min, rig.bot.names = 2.0, {}  # 400: it fits, but it is more than was set
    rig.tick()
    assert rig.opened() == [] and "NITRO asks: BUY 2 " in rig.said[-1] and "more than the 0.1 you set" in rig.said[-1]


def test_a_strong_case_takes_the_bigger_size(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD), ema=lesson(GOOD))
    rig.bot.s.set("gold_lots", 0.10)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()  # it made money in the backtest, but the longer trend is not known: no strong case
    assert [s[3] for s in rig.opened()] == [0.1]
    rig.bot.s.set("gold_lots_strong", 0.15)
    rig.terminal.open_positions.clear()
    rig.tick()
    assert [s[3] for s in rig.opened()] == [0.1, 0.1] and "bigger size" not in took(rig)[-1]
    upwards(rig)
    rig.terminal.open_positions.clear()
    rig.tick()
    assert [s[3] for s in rig.opened()] == [0.1, 0.1, 0.15]
    assert "risk about 30.00 USD (0.3% of the account)\nThe case is strong, so it asked for the bigger size.\nBull: " in took(rig)[-1]
    rig.terminal.open_positions.clear()
    rig.plans = {"nitro": Setup(-1, 2.0, 4.0)}  # against that trend
    rig.tick()
    assert [s[3] for s in rig.opened()][-1] == 0.1
    rig.bot.s.set("gold_lots", 0.0)  # the bigger size is for gold in fixed sizes only
    rig.terminal.open_positions.clear()
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert [s[3] for s in rig.opened()][-1] == 1.0 and "bigger size" not in took(rig)[-1]


def test_a_case_is_not_strong_while_the_styles_own_trades_lose(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD))
    upwards(rig)
    rig.bot.s.set("gold_lots", 0.10)
    rig.bot.s.set("gold_lots_strong", 0.15)
    rig.terminal.past = [Closed(n, GOLD, 1, MAGIC + 1, -5.0, 100 + n) for n in range(10)]
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert [s[3] for s in rig.opened()] == [0.1] and "bigger size" not in took(rig)[0]
    assert "this style's own trades: 10, 0 won" in took(rig)[0]


def test_a_yes_takes_the_size_that_was_asked_about(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD))
    upwards(rig)
    rig.bot.s.set("gold_lots", 0.10)
    rig.bot.s.set("gold_lots_strong", 0.15)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.tick()
    assert "NITRO asks: BUY 0.15" in rig.said[-1] and "risk about 30.00 USD (0.3% of the account)" in rig.said[-1]
    assert rig.bot.command("/yes 1") == f"Taking it: nitro {GOLD}."
    assert [s[3] for s in rig.opened()] == [0.15]
    assert rig.bot.tally["nitro"]["ends"] == {"put to you as a question": 1, "taken with your yes": 1}


def test_a_bare_yes_needs_to_know_which_question(rig):
    rig.bot.store.set(**{"off:crypto": ""})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.tick()
    assert len(rig.bot.questions) == 4
    assert rig.bot.command("/yes") == ("Which one? Open are question 1, 2, 3, 4. Press the button under the question, "
                                       "or send /yes and its number.")
    assert rig.bot.command("/no").endswith("or send /no and its number.") and rig.opened() == []
    assert rig.bot.command("/yes 9") == "There is no open question with that number. It may have lapsed."
    for n in (2, 3, 4):
        rig.bot.command(f"/no {n}")
    assert rig.bot.command("/yes") == f"Taking it: nitro {GOLD}." and len(rig.opened()) == 1
    assert rig.bot.command("/yes") == "There is no open question with that number. It may have lapsed."


def test_coins_are_sized_by_risk_whatever_gold_is_set_to(rig):
    rig.bot.store.set(**{"off:crypto": ""})
    rig.bot.s.set("gold_lots", 0.10)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert [(s[1], s[3]) for s in rig.opened()] == [(GOLD, 0.1), ("ETHUSD", 1.0), ("SOLUSD", 1.0), ("XRPUSD", 0.9)]


def test_the_smallest_trade_is_put_to_the_owner_up_to_what_one_trade_may_lose(rig):
    rig.terminal.volume_min = 2.0  # it loses 400: twice nitro's share, but less than the 500 one trade may lose
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.opened() == [] and rig.said[-1].startswith(f"NITRO asks: BUY 2 {GOLD} at about 100.1?")
    assert "the smallest trade the broker allows risks 400.00 USD, more than the 200.00 this style may" in rig.said[-1]
    assert "risk about 400.00 USD (4.0% of the account)" in rig.said[-1]
    rig.bot.command("/off ask")  # no more questions: the one that is open can still be answered
    assert rig.bot.command("/yes 1") == f"Taking it: nitro {GOLD}."
    assert [s[3] for s in rig.opened()] == [2.0]
    rig.terminal.open_positions.clear()
    rig.bot.command("/off ask")
    rig.tick()
    assert len(rig.opened()) == 1 and "the smallest trade the broker allows risks 400.00 USD" in rig.said[-1]
    assert rig.said[-1].startswith(f"NITRO skipped a signal on {GOLD}")


def test_sizes_says_what_each_style_would_trade_on_gold(rig):
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)  # candles of 2.0 from high to low
    assert rig.bot.command("/sizes").startswith("Gold is not known yet.")
    rig.tick()
    said = rig.bot.command("/sizes")
    assert said.startswith(f"What a trade on {GOLD} would be right now, with 10,000.00 USD in the account:")
    assert "NITRO: stop-loss about 3.00 away. 0.66 lots, which lose 198.00 USD (2.0%) at the stop-loss" in said
    assert "SNIPER: stop-loss about 4.00 away. 0.12 lots, which lose 48.00 USD (0.5%) at the stop-loss" in said
    assert "SWING: stop-loss about 5.00 away. 0.2 lots, which lose 100.00 USD (1.0%)" in said and "strong case" not in said
    assert said.buttons == [[("« Settings", "~settings")]]
    rig.bot.s.set("gold_lots", 2.0)
    rig.bot.s.set("gold_lots_strong", 3.0)
    said = rig.bot.command("/sizes")
    assert ("NITRO: stop-loss about 3.00 away. 1.66 lots, which lose 498.00 USD (5.0%) at the stop-loss (2 lots would "
            "risk 600.00 USD, and one trade may lose at most 500.00, so it is 1.66)") in said
    assert "A strong case asks for 3 lots, cut in the same way." in said
    rig.bot.s.set("gold_lots", 0.0)
    rig.terminal.volume_min, rig.bot.names = 1.5, {}
    rig.tick()
    said = rig.bot.command("/sizes")
    assert ("NITRO: stop-loss about 3.00 away. it would ask you first: the smallest trade the broker allows risks "
            "450.00 USD, more than the 200.00 this style may") in said
    assert ("MODERATE: stop-loss about 5.00 away. no trade: the smallest trade the broker allows would risk 750.00 "
            "USD, and one trade may lose at most 500.00") in said
    # A trade without a stop-loss leaves no room for another.
    rig.terminal.open_positions.append(Position(5, GOLD, 1, 1.0, 100.0, 0.0, 0.0, MAGIC + 1, 10**9))
    assert "NITRO: stop-loss about 3.00 away. no trade: the open trades use up the risk" in rig.bot.command("/sizes")
    rig.terminal.tick = lambda symbol: (_ for _ in ()).throw(Mt5Error("No price"))
    assert rig.bot.command("/sizes").startswith("MetaTrader 5 did not answer: No price")


# The trailing stop and the entry price ---------------------------------------------


def test_the_stop_follows_every_trade_when_the_owner_says_so(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BAD))  # the backtest is against it
    market = Market(rig)
    market.finish(105.0, 104.0)
    assert market.position.sl == 98.1
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    rig.bot.s.set("trail_always", 1.0)
    market = Market(rig)
    market.finish(101.0, 100.5)  # not far enough ahead yet
    assert market.position.sl == 98.1
    market.finish(102.2, 102.0)
    assert market.position.sl == 100.2 and rig.said[-1] == (
        f"NITRO moved the stop-loss of {GOLD} from 98.1 to 100.2. That is its entry price or better: this trade can "
        "lose no more than its costs.")
    market.finish(104.2, 104.0)
    assert market.position.sl == 102.2 and rig.said[-1] == f"NITRO moved the stop-loss of {GOLD} from 100.2 to 102.2"
    assert "trailing stops on every trade but swing's: on" in rig.bot.status()
    rig.bot.command("/off trail")  # the switch still ends it
    market.finish(108.0, 107.0)
    assert market.position.sl == 102.2


def test_the_stop_goes_to_the_entry_price_without_waiting_for_the_candle(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BAD))
    rig.bot.s.set("trail_always", 1.0)
    market = Market(rig)
    assert "Once the price reaches 102.1, the stop-loss moves to the entry price, and follows the price from there." in took(rig)[0]
    rig.terminal.price[GOLD] = (102.0, 102.1)  # not quite one stop distance ahead
    rig.tick(new_candle=False)
    assert market.position.sl == 98.1
    rig.terminal.price[GOLD] = (102.1, 102.2)
    rig.tick(new_candle=False)
    assert market.position.sl == 100.1 and rig.said[-1] == (
        f"NITRO moved the stop-loss of {GOLD} from 98.1 to 100.1. That is its entry price or better: this trade can "
        "lose no more than its costs.")
    sent = len(rig.terminal.sent)
    rig.terminal.price[GOLD] = (105.0, 105.1)  # further ahead: that waits for the candle
    rig.tick(new_candle=False)
    assert len(rig.terminal.sent) == sent and market.position.sl == 100.1
    market.finish(105.5, 105.0)
    assert market.position.sl == 103.5 and f"NITRO moved the stop-loss of {GOLD} from 100.1 to 103.5" in rig.said
    # Where a candle has finished that far ahead, the stop goes where it belongs in one step.
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    market = Market(rig)
    said = len(rig.said)
    market.finish(103.5, 103.0)
    assert market.position.sl == 101.5 and [s for s in rig.said[said:] if "moved the stop-loss" in s] == [
        f"NITRO moved the stop-loss of {GOLD} from 98.1 to 101.5. That is its entry price or better: this trade can "
        "lose no more than its costs."]
    # Stopped at the entry price, the report says so.
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    market = Market(rig)
    ticket = market.position.ticket
    rig.terminal.price[GOLD] = (102.3, 102.4)
    rig.tick(new_candle=False)
    rig.terminal.outcomes[ticket] = (-0.3, "stop-loss")
    rig.terminal.open_positions.clear()
    rig.tick(new_candle=False)
    assert any(f"CLOSED nitro {GOLD} long: -0.30 USD (stop-loss at its entry price)" in s for s in rig.said)


def test_a_trade_sold_short_goes_to_its_entry_price_too_and_the_switch_stops_it(rig, tmp_path):
    rig.bot.s.set("trail_always", 1.0)
    market = Market(rig, side=-1)  # sold at 100, stop 102
    assert "Once the price reaches 98, the stop-loss moves to the entry price" in took(rig)[0]
    rig.terminal.price[GOLD] = (97.8, 98.1)  # it is bought back at the higher of the two prices
    rig.tick(new_candle=False)
    assert market.position.sl == 102.0
    rig.terminal.price[GOLD] = (97.7, 98.0)
    rig.terminal.move_stop = lambda pos, sl: Answer(10016, "Invalid stops")  # refused: tried again next round
    rig.tick(new_candle=False)
    assert market.position.sl == 102.0
    rig.terminal.move_stop = lambda pos, sl: FakeTerminal.move_stop(rig.terminal, pos, sl)
    rig.tick(new_candle=False)
    assert market.position.sl == 100.0
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    rig.bot.command("/off trail")
    rig.bot.store.clear("seen:")  # the same candle may give its signal again
    market = Market(rig, side=-1)
    assert len(took(rig)) == 2 and "Once the price reaches" not in took(rig)[-1]
    rig.terminal.price[GOLD] = (95.0, 95.1)
    rig.tick(new_candle=False)
    market.finish(100.5, 95.0, low=94.0)
    assert market.position.sl == 102.0


def test_only_the_owners_wish_moves_a_stop_between_candles(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))  # the backtest favours it, the owner has set nothing
    market = Market(rig)
    assert ("Once the price reaches 102.1, the stop-loss moves to the entry price when that candle finishes, and "
            "follows the price from there.") in took(rig)[0]
    rig.terminal.price[GOLD] = (103.0, 103.1)
    rig.tick(new_candle=False)
    assert market.position.sl == 98.1  # the backtest only knows finished candles
    market.finish(103.5, 103.0)
    assert market.position.sl == 101.5
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BAD))
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    Market(rig)
    assert "Once the price reaches" not in took(rig)[-1]


def test_a_stop_nearer_than_the_broker_allows_waits(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))
    market = Market(rig)
    market.finish(105.5, 103.55)  # the stop belongs at 103.5, five points under the price: the broker wants eleven
    assert market.position.sl == 98.1 and not any("moved the stop-loss" in s for s in rig.said)
    rig.terminal.price[GOLD] = (103.7, 103.8)
    rig.tick(new_candle=False)
    assert market.position.sl == 103.5


def test_a_stop_is_not_sent_again_for_a_difference_no_broker_can_see(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))
    market = Market(rig)
    market.finish(105.5, 104.5)
    assert market.position.sl == 103.5
    rig.terminal.open_positions[0] = dataclasses.replace(market.position, sl=103.5 + 1e-9)  # as a broker may report it
    sent = len(rig.terminal.sent)
    rig.tick(new_candle=False)
    assert len(rig.terminal.sent) == sent


def test_the_long_view_keeps_its_stop_where_it_is(rig, tmp_path):
    for trail, stop in ((BAD, 98.1), (BETTER, 100.2)):  # unless the backtest favours a trailing stop there
        rig.terminal.open_positions.clear()
        rig.terminal.price[GOLD] = (100.0, 100.1)
        teach(rig, tmp_path, swing=lesson(GOOD, trail=trail))
        rig.bot.s.set("trail_always", 1.0)
        market = Market(rig, style="swing")
        assert ("Once the price reaches" in took(rig)[-1]) == (trail is BETTER)
        rig.terminal.price[GOLD] = (103.0, 103.1)
        rig.tick(new_candle=False)
        assert market.position.sl == 98.1  # and never between candles
        market.finish(102.2, 102.0)
        assert market.position.magic == MAGIC + 5 and market.position.sl == stop


def test_a_trade_that_was_open_before_is_not_followed_all_of_a_sudden(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BAD))
    market = Market(rig)
    market.finish(101.0, 100.5)
    rig.bot.s.set("trail_always", 1.0)
    market.finish(110.0, 104.0)  # it would be closed at once, had the stop followed all along
    assert market.position.sl == 98.1 and len(rig.terminal.open_positions) == 1


def test_the_owner_moves_a_stop_to_the_entry_price(rig):
    assert rig.bot.command("/be") == "The bot has no open trade."
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    ticket = rig.terminal.open_positions[0].ticket
    assert took(rig)[0].buttons == [[("Close it", f"close {ticket}"), ("Stop to entry price", f"be {ticket}")]]
    which = rig.bot.command("/be")
    assert which.startswith("Whose stop-loss") and which.buttons == [[(f"nitro {GOLD} +0.00 USD", f"be {ticket}")]]
    assert rig.bot.command("/be 999").buttons == which.buttons
    early = rig.bot.command(f"/be {ticket}")
    assert early.startswith(f"nitro {GOLD}: not yet. The price (100) has to be above the entry price 100.1 first")
    rig.terminal.price[GOLD] = (100.2, 100.3)  # above it, but nearer than the broker lets a stop be
    assert "not yet" in rig.bot.command(f"/be {ticket}") and rig.terminal.open_positions[0].sl == 98.1
    rig.terminal.price[GOLD] = (100.6, 100.7)
    done = rig.bot.command(f"/be {ticket}")
    assert done == (f"nitro {GOLD}: stop-loss moved from 98.1 to the entry price 100.1. From here this trade can lose "
                    "no more than its costs.")
    assert rig.terminal.open_positions[0].sl == 100.1 and rig.terminal.sent[-1] == ("stop", ticket, 100.1)
    again = rig.bot.command(f"/be {ticket}")
    assert again == f"nitro {GOLD}: its stop-loss (100.1) is at its entry price or better already."
    # When that stop is hit, the report says what it was.
    rig.terminal.outcomes[ticket] = (-0.4, "stop-loss")
    rig.terminal.open_positions.clear()
    rig.plans = {}
    rig.tick()
    closed = next(s for s in rig.said if s.startswith("CLOSED"))
    assert f"CLOSED nitro {GOLD} long: -0.40 USD (stop-loss at its entry price)" in closed
    assert closed.buttons == [[("Status", "status"), ("Profit", "profit")]]


def test_a_stop_at_the_entry_price_works_for_a_trade_sold_short_and_can_fail(rig):
    rig.plans = {"nitro": Setup(-1, 2.0, 4.0)}
    rig.tick()
    ticket = rig.terminal.open_positions[0].ticket  # sold at 100, stop 102
    assert "has to be below the entry price 100 first" in rig.bot.command(f"/be {ticket}")
    rig.terminal.price[GOLD] = (99.7, 100.05)  # it is bought back at the higher price, and that is still above
    assert "not yet. The price (100.05) has to be below the entry price 100 first" in rig.bot.command(f"/be {ticket}")
    rig.terminal.price[GOLD] = (99.4, 99.5)
    rig.terminal.move_stop = lambda pos, sl: Answer(10016, "Invalid stops")
    assert rig.bot.command(f"/be {ticket}") == f"nitro {GOLD}: the broker did not move the stop-loss (Invalid stops)."
    rig.terminal.move_stop = lambda pos, sl: None
    assert "(no answer)" in rig.bot.command(f"/be {ticket}")
    assert "moved" not in json.loads(rig.bot.store.get("notes"))[str(ticket)]
    rig.terminal.move_stop = lambda pos, sl: FakeTerminal.move_stop(rig.terminal, pos, sl)
    assert "moved from 102 to the entry price 100." in rig.bot.command(f"/be {ticket}")


def test_a_stop_moved_by_hand_does_not_spoil_the_trailing_stop(rig, tmp_path):
    rig.bot.s.set("trail_always", 1.0)
    rig.plans = {"nitro": Setup(1, 2.0, 0)}
    rig.tick()
    pos = rig.terminal.open_positions[0]
    rig.terminal.price[GOLD] = (100.6, 100.7)
    rig.bot.command(f"/be {pos.ticket}")  # before the bot has looked at its new trade once
    note = json.loads(rig.bot.store.get("notes"))[str(pos.ticket)]
    assert note["first"] == pytest.approx(2.0) and note["moved"] == "even" and "trail" not in note
    rig.plans = {}
    rig.tick(new_candle=False)
    note = json.loads(rig.bot.store.get("notes"))[str(pos.ticket)]
    assert note["trail"] is True and note["first"] == pytest.approx(2.0)  # by the first distance, not by none


# Why -------------------------------------------------------------------------------


def test_why_tells_what_became_of_each_signal(rig, tmp_path):
    teach(rig, tmp_path, crypto=True, nitro=lesson(BAD), ema=lesson(GOOD))
    assert rig.bot.command("/why").startswith("No candle has finished since the count began.")
    rig.plans = {"nitro": Setup(1, 2.0, 4.0), "ema": Setup(1, 2.0, 0)}
    rig.tick()
    why = rig.bot.command("/why")
    assert why.startswith("What became of each signal since 20")
    assert "NITRO: 4 finished candles. 4 setups: put to you as a question (3), left by the judge (1). The last: " in why
    assert " UTC on XRPUSD, put to you as a question\nMODERATE: 4 finished candles. No setup\n" in why
    assert "EMA: 2 finished candles. 2 setups: taken (1), put to you as a question (1). The last: " in why
    assert "SWING: 2 finished candles. No setup\n\nWhat can be done about it:\nThe judge left what lost money in " in why
    assert "/lessons\nA question lapses when it is not answered in time." in why
    assert f"Right now:\nNITRO (15m candles): looking for a trade on ETHUSD, SOLUSD, XRPUSD; not on {GOLD} (held back" in why
    assert "The last arguments about a trade:" in why and why.count("Judge: ask the owner") == 3  # the last three
    assert why.buttons[0][0] == ("Count afresh", "~why new")
    rig.tick()  # the same again, and what is open is not looked at
    why = rig.bot.command("/why")
    assert ("EMA: 4 finished candles, 1 of them not looked at: it held a trade there (1). 3 setups: put to you as a "
            "question (2), taken (1). The last: ") in why
    # It is kept over a restart, and begun afresh when the owner says so.
    again = Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram)
    assert again.tally == rig.bot.tally and again.tally["nitro"]["candles"] == 8
    assert rig.bot.command("/why new").startswith("No candle has finished since the count began.")
    rig.tick(new_candle=False)
    assert Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram).tally == {}


def test_why_counts_what_kept_a_style_from_looking(rig):
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.bot.command("/off nitro")
    rig.tick()
    rig.bot.command("/on nitro")
    rig.bot.command("/pause")
    rig.tick()
    rig.bot.command("/resume")
    rig.terminal.allowed = False
    rig.tick()
    rig.terminal.allowed, rig.bot.store = True, rig.bot.store
    rig.bot.store.set(**{f"cool:nitro:{GOLD}": repr(time.time() + 3600)})
    rig.tick()
    own = rig.bot.tally["nitro"]
    # With coins switched off, each round is one candle of gold and three of coins that are not looked at.
    assert own["candles"] == 16 and own["setups"] == 1
    assert own["idle"] == {"switched off": 4 + 3 + 3, "paused by you": 4, "resting after losses": 1}
    assert own["ends"] == {"MetaTrader did not let the bot trade": 1}
    why = rig.bot.command("/why")
    assert ("NITRO: 16 finished candles, 15 of them not looked at: switched off (10), paused by you (4), resting "
            "after losses (1). 1 setup: MetaTrader did not let the bot trade (1). The last: ") in why
    assert 'Turn on the "Algo Trading" button in MetaTrader 5.' in why and "To continue: /resume" in why
    assert "To switch it on again: /switches" in why


def test_why_names_what_stopped_an_order(rig):
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.terminal.price[GOLD] = (100.0, 100.7)  # too wide a spread
    rig.tick()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    rig.terminal.answers = [Answer(10018, "Market closed")]
    rig.tick()
    rig.terminal.answers = [Answer(10006, "Rejected: no money")]
    rig.tick()
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.bot.command("/off ask")
    rig.tick()
    rig.bot.command("/on ask")
    rig.tick()
    rig.bot.command("/no 1")
    assert rig.bot.tally["nitro"]["ends"] == {
        "the spread is too wide": 1, "the market is closed": 1, "the broker refused the order": 1,
        "it nearly fitted, and asking is switched off": 1, "put to you as a question": 1, "left at your word": 1}
    assert "Gold does not trade at weekends" in rig.bot.command("/why")


def test_a_setup_that_ends_in_an_error_is_counted_too(rig):
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.terminal.loss_per_lot = lambda *a: None  # MetaTrader cannot say what the trade would risk
    rig.tick()
    assert rig.opened() == [] and rig.bot.tally["nitro"]["ends"] == {"stopped by an error": 1}
    assert any(s.startswith(f"{GOLD}: MetaTrader could not work out the risk") for s in rig.said)
    assert "1 setup: stopped by an error (1)" in rig.bot.command("/why")


def test_the_count_begins_afresh_with_another_account(rig):
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.bot.tally["nitro"]["ends"] == {"taken": 1}
    rig.terminal.login, rig.plans = 8, {}
    rig.terminal.open_positions.clear()
    rig.tick()
    assert "ends" not in rig.bot.tally["nitro"] and rig.bot.tally["nitro"]["candles"] == 4
    assert json.loads(rig.bot.store.get("tally")) == rig.bot.tally


# The long view -----------------------------------------------------------------------


def test_swing_trades_the_daily_candles_by_moderates_rules():
    assert SWING.timeframe == "1d" and SWING.only == ("gold", "BTCUSD") and list(styles.STYLES)[-1] == "swing"
    assert magic(SWING) == MAGIC + 5 and mt5test.HIGHER["1d"] == "1w" and mt5test.SECONDS["1w"] == 7 * 86400
    bars = trend(700, 100, 0.5)
    for i in range(640, 690):
        bars[i][4] = bars[i - 1][4] - 1.2
    for i in range(690, 700):
        bars[i][4] = bars[i - 1][4] + 6
    for b in bars:
        b[2], b[3] = b[4] + 1, b[4] - 1
    for n in range(650, 701):
        assert setup(SWING, bars[:n]) == setup(MODERATE, bars[:n])
        assert leave(SWING, bars[:n], 1, 3) == leave(MODERATE, bars[:n], 1, 3)
        assert leave(SWING, bars[:n], -1, 3) == leave(MODERATE, bars[:n], -1, 3)
    crossed = [n for n in range(650, 701) if setup(SWING, bars[:n])]
    assert len(crossed) == 1 and leave(SWING, bars[: crossed[0]], -1, 3) == "trend ended"


def test_the_long_view_reads_the_three_averages():
    up, down = trend(400, 100, 0.5), trend(400, 300, -0.5)
    assert long_views(up)[-1] == 1 and long_views(down)[-1] == -1 and long_views(up)[0] == 0
    turned = [*up, *trend(20, up[-1][4], -1.5)]  # the 20 falls below the 50, the price is still above the 200
    assert long_views(turned)[-1] == 0 and long_views(turned)[-10] == 1 and len(long_views(turned)) == 420
    assert long_views([*up, *trend(40, up[-1][4], -1.5)])[-1] == -1


def test_every_style_has_its_candles_and_the_longer_ones():
    for style in styles.STYLES.values():
        longer = mt5test.HIGHER[style.timeframe]
        for timeframe in (style.timeframe, longer):
            assert timeframe in mt5test.COUNTS and timeframe in mt5test.SECONDS and timeframe in TIMEFRAMES
        assert mt5test.SECONDS[longer] > mt5test.SECONDS[style.timeframe]
        assert mt5test.COUNTS[longer] >= mt5test.HIGHER_BARS and mt5test.COUNTS[style.timeframe] > style.bars
    assert (TIMEFRAMES["1d"], TIMEFRAMES["1w"]) == (16408, 32769)  # MetaTrader's TIMEFRAME_D1 and TIMEFRAME_W1


def test_swing_trades_gold_and_bitcoin_only(rig):
    rig.bot.store.set(**{"off:crypto": ""})
    rig.plans = {"swing": Setup(-1, 2.0, 0)}
    rig.tick()
    assert [(s[1], s[2], s[6]) for s in rig.opened()] == [(GOLD, -1, MAGIC + 5), ("BTCUSD", -1, MAGIC + 5)]
    assert f"SWING (1d candles): holds {GOLD} short 0.5 from 100, stop 102; holds BTCUSD short 0.5 from 100, stop 102" in rig.bot.status()
    assert rig.bot.command("/switches").buttons[1] == [("ema: on", "~off ema"), ("swing: on", "~off swing")]
    assert "Switched off: swing" in rig.bot.command("/off swing")


def test_a_slow_style_waits_longer_for_an_answer(rig, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(mt5_module.time, "monotonic", lambda: clock[0])
    rig.plans = {"swing": Setup(1, 2.0, 0, "nearly"), "nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.tick()
    asked = {s.split(" asks")[0]: s for s in rig.said if " asks: " in s}
    assert "Without an answer it lapses in 6 hours." in asked["SWING"]
    assert "Without an answer it lapses in 10 minutes." in asked["NITRO"]
    lapses = {q[1].name: q[0] - 1000.0 for q in rig.bot.questions.values()}
    assert lapses == {"swing": 6 * 3600, "nitro": 600}
    rig.plans = {"sniper": Setup(1, 2.0, 0, "nearly"), "ema": Setup(1, 2.0, 0, "nearly")}
    rig.tick()
    asked = {s.split(" asks")[0]: s for s in rig.said if " asks: " in s}
    assert "lapses in 60 minutes." in asked["SNIPER"] and "lapses in 15 minutes." in asked["EMA"]


def test_the_outlook_tells_where_each_symbol_is_heading(rig, tmp_path):
    teach(rig, tmp_path, crypto=True, swing=lesson(GOOD))
    daily = {GOLD: trend(400, 100, 0.5), "BTCUSD": trend(400, 300, -0.5), "ETHUSD": trend(100, 100, 0.5)}
    whole = rig.terminal.bars

    def bars(symbol, timeframe, count):
        if timeframe != "1d":
            return whole(symbol, timeframe, count)
        if symbol == "SOLUSD":
            raise Mt5Error("not loaded")
        return daily.get(symbol, [])[-count:]

    rig.terminal.bars = bars
    rig.tick()
    said = rig.bot.command("/outlook")
    assert said.startswith("The big picture, from daily candles:\n")
    assert f"{GOLD}: UP for more than 200 days. Price 300, 5 days +0.8%, 21 days +3.6%. SWING waits for its next signal there. " in said
    assert "In the backtest it made +40R in 200 trades there, 60 of them won." in said
    assert "BTCUSD: DOWN for more than 200 days. Price 100, 5 days -2.4%, 21 days -9.5%. SWING waits" in said
    assert "ETHUSD: too few daily candles to say (100)" in said and "SOLUSD: too few daily candles to say (0)" in said
    assert "not a forecast" in said and said.buttons[0] == [("News", "~news"), ("Lessons", "~lessons")]
    rig.terminal.open_positions.append(Position(9, GOLD, 1, 0.01, 290.0, 280.0, 0.0, MAGIC + 5, 10**9, 12.0))
    rig.bot.command("/off swing")
    said = rig.bot.command("/outlook")
    assert f"{GOLD}: UP for more than 200 days. Price 300, 5 days +0.8%, 21 days +3.6%. SWING holds it long, now +12.00 USD." in said
    assert "BTCUSD: DOWN for more than 200 days. Price 100, 5 days -2.4%, 21 days -9.5%. SWING does not trade it: switched off." in said
    # A direction that began inside the candles at hand is dated.
    daily[GOLD] = [*trend(400, 100, 0.5), *trend(40, 300, -1.5)]
    assert f"{GOLD}: DOWN for 12 days. Price 240, " in rig.bot.command("/outlook")
    daily[GOLD] = [*trend(400, 100, 0.5), *trend(20, 300, -1.5)]
    assert f"{GOLD}: no clear direction for 5 days. Price 270, " in rig.bot.command("/outlook")


# News --------------------------------------------------------------------------------


def calendar(*events):
    """The calendar as the site sends it: (minutes from now, title, currency, impact)."""
    def stamp(minutes):
        return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + minutes * 60))

    return json.dumps([{"title": title, "country": currency, "date": stamp(minutes), "impact": impact,
                        "forecast": "", "previous": ""} for minutes, title, currency, impact in events])


def feed(*titles):
    items = "".join(f"<item><title>{title}</title></item>" for title in titles)
    return f'<?xml version="1.0"?><rss><channel><title>the feed itself</title>{items}</channel></rss>'


def test_the_calendar_is_read_as_it_comes():
    text = json.dumps([
        {"title": "CPI m/m", "country": "USD", "date": "2026-12-30T14:00:00-05:00", "impact": "High"},
        {"title": "No date", "country": "USD", "impact": "High"}, "not a row at all",
        {"title": "Bad date", "country": "USD", "date": "tomorrow", "impact": "High"},
        {"title": "Earlier", "country": "EUR", "date": "2026-12-29T08:00:00+01:00", "impact": "Low"},
    ])
    assert news_module.read(text) == [Event(1798527600.0, "Earlier", "EUR", "Low"), Event(1798657200.0, "CPI m/m", "USD", "High")]
    assert Event(1798657200.0, "CPI m/m", "USD", "High").when() == "Wed 30 Dec 19:00"


def test_big_news_for_the_dollar_is_near_only_inside_its_window(monkeypatch):
    news = News(fetch=lambda url, **params: calendar(
        (20, "CPI m/m", "USD", "High"), (-50, "Fed Chair Speaks", "USD", "High"), (5, "PMI", "USD", "Medium"),
        (5, "ECB Rate", "EUR", "High"), (5, "Bank Holiday", "USD", "Holiday"), (3000, "NFP", "USD", "High"),
        (-120, "Core PCE", "USD", "High")))  # two hours ago: no longer worth a line
    assert news.near(30) is None and not news.known and news.coming() == []  # nothing is known before it is fetched
    news.refresh()
    assert news.known and news.near(30).title == "CPI m/m" and news.near(19) is None and news.near(0) is None
    assert news.near(60).title == "Fed Chair Speaks" and news.near(30, ("EUR",)).title == "ECB Rate"
    assert [e.title for e in news.coming()] == ["Fed Chair Speaks", "PMI", "CPI m/m", "NFP"]
    assert [e.title for e in news.coming(1)] == ["Fed Chair Speaks", "PMI", "CPI m/m"]
    real = time.time()
    monkeypatch.setattr(news_module.time, "time", lambda: real + 4 * 86400)  # a calendar that old says nothing
    assert not news.known and news.near(10**6) is None and news.coming(10**6) == []


def test_last_weeks_calendar_is_not_taken_for_this_weeks(monkeypatch):
    def utc(text):
        return datetime.fromisoformat(text + "+00:00").timestamp()

    # The calendar lists one week. Its last entry tells which: it counts until the Monday after, 06:00 UTC.
    for last, end in (("2026-12-25T13:30", "2026-12-28T06:00"), ("2026-12-24T19:00", "2026-12-28T06:00"),
                      ("2026-12-26T23:00", "2026-12-28T06:00"), ("2026-12-27T04:30", "2026-12-28T06:00"),
                      ("2026-12-28T13:30", "2027-01-04T06:00"), ("2027-01-01T00:00", "2027-01-04T06:00")):
        assert news_module.week_end(utc(last)) == utc(end), last
    clock, asked = [utc("2026-12-26T12:00")], []
    monkeypatch.setattr(news_module.time, "time", lambda: clock[0])
    week = json.dumps([{"title": "GDP q/q", "country": "USD", "date": "2026-12-23T13:30:00+00:00", "impact": "High"},
                       {"title": "Bank Holiday", "country": "USD", "date": "2026-12-25T08:00:00+00:00", "impact": "Holiday"}])
    text = [week]
    news = News(fetch=lambda url, **params: asked.append(url) or text[0])
    news.refresh()
    assert news.known and len(asked) == 1
    clock[0] = utc("2026-12-28T05:59")  # the site has not answered since
    text[0] = None
    assert news.known and news.near(10**6).title == "GDP q/q"
    clock[0] = utc("2026-12-28T06:00")
    assert not news.known and news.near(10**6) is None and news.coming(10**6) == []
    # Still last week's when it is fetched again: asked for every half hour, not every six hours.
    text[0] = week
    news.refresh()
    assert len(asked) == 2 and not news.known
    clock[0] += 1799
    news.refresh()
    assert len(asked) == 2
    clock[0] += 2
    text[0] = json.dumps([{"title": "NFP", "country": "USD", "date": "2027-01-01T13:30:00+00:00", "impact": "High"}])
    news.refresh()
    assert len(asked) == 3 and news.known
    clock[0] += 6 * 3600 - 1
    news.refresh()
    assert len(asked) == 3
    clock[0] += 2
    text[0] = "[]"  # a calendar without entries is not believed either
    news.refresh()
    assert len(asked) == 4 and not news.known


def test_the_calendar_is_fetched_seldom_and_kept_on_disk(tmp_path, monkeypatch):
    clock, asked = [1_800_000_000.0], []  # a Friday morning
    monkeypatch.setattr(news_module.time, "time", lambda: clock[0])
    text = calendar((20, "CPI m/m", "USD", "High"))

    def fetch(url, **params):
        asked.append(url)
        if text is None:
            raise OSError("no internet")
        return text

    path = tmp_path / "data" / "calendar.json"
    news = News(path, fetch)
    news.refresh()
    news.refresh()
    assert asked == [news_module.CALENDAR] and len(news.events) == 1 and path.exists()
    clock[0] += 6 * 3600 - 1
    news.refresh()
    assert len(asked) == 1
    clock[0] += 2
    text = None  # the site is down: what is known stays, and it is not asked again at once
    news.refresh()
    news.refresh()
    assert len(asked) == 2 and len(news.events) == 1
    clock[0] += 1799
    news.refresh()
    assert len(asked) == 2
    clock[0] += 2
    news.refresh()
    assert len(asked) == 3
    again = News(path, fetch)  # after a restart it is read from the disk
    assert again.events == news.events and again.at == news.at
    again.refresh()
    assert len(asked) == 4  # and fetched, because it is old by now
    path.write_text("{")
    assert News(path, fetch).events == [] and News(tmp_path / "none.json", fetch).at == 0.0
    text = "<html>Rate limited</html>"
    broken = News(path, fetch)
    broken.refresh()
    assert broken.events == [] and not broken.known and path.read_text() == "{"


def test_headlines_are_read_from_a_feed_and_kept_for_a_while(monkeypatch):
    clock, asked = [1_800_000_000.0], []
    monkeypatch.setattr(news_module.time, "time", lambda: clock[0])

    def fetch(url, **params):
        asked.append((url, params["q"]))
        if "bitcoin" in params["q"]:
            raise OSError("no internet")
        return feed("Gold  falls\n as dollar firms - Reuters", "Gold falls as dollar firms - Reuters", "B", "C", "D", "E")

    news = News(fetch=fetch)
    assert news.headlines("gold price") == ["Gold falls as dollar firms - Reuters", "B", "C", "D"]
    assert news.headlines("gold price", 2) == ["Gold falls as dollar firms - Reuters", "B", "C", "D"]  # as kept
    assert asked == [(news_module.HEADLINES, "gold price when:1d")]
    assert news.headlines("bitcoin") == [] and news.headlines("bitcoin") == [] and len(asked) == 2
    clock[0] += 901
    news.headlines("gold price")
    assert len(asked) == 3
    assert news_module.titles(feed("x" * 300), 5) == ["x" * 160] and news_module.titles(feed(), 5) == []
    for bad in ('<!DOCTYPE rss [<!ENTITY a "aaaa">]><rss><channel><item><title>&a;</title></item></channel></rss>',
                '<!doctype html><html></html>', "not a feed"):
        with pytest.raises(Exception):
            news_module.titles(bad, 5)


def test_a_page_is_fetched_with_a_time_limit_and_a_size_limit(monkeypatch):
    asked = {}

    class Reply:
        content, text = b"x" * 10, "the page"

        def raise_for_status(self):
            pass

    def get(url, **kwargs):
        asked.update(kwargs, url=url)
        return Reply()

    monkeypatch.setattr(news_module.requests, "get", get)
    assert news_module.get("https://example.com/feed", q="gold") == "the page"
    assert asked["timeout"] == news_module.TIMEOUT and asked["params"] == {"q": "gold"} and asked["url"] == "https://example.com/feed"
    Reply.content = b"x" * (news_module.LIMIT + 1)
    with pytest.raises(ValueError):
        news_module.get("https://example.com/feed")


def test_no_trade_is_opened_around_big_news(rig):
    rig.bot.news = News(fetch=lambda url, **params: calendar((20, "CPI m/m", "USD", "High")))
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.opened() == [] and rig.bot.tally["nitro"]["ends"] == {"big news was near": 1}
    assert rig.said[-1].startswith("No new trades around big news for the dollar: CPI m/m, ")
    assert f"UTC. NITRO left a setup on {GOLD}. To trade through news: /off news" in rig.said[-1]
    rig.tick()
    assert len([s for s in rig.said if "around big news" in s]) == 1  # said once for each piece of news
    assert "No trade is opened around big news for the dollar: /news" in rig.bot.command("/why")
    rig.bot.command("/off news")
    rig.tick()
    assert len(rig.opened()) == 1
    assert "No new trades around big news for the dollar: OFF" in rig.bot.status()
    assert rig.bot.command("/switches").buttons[3][3] == ("news: OFF", "~on news")
    rig.bot.command("/on news")
    assert "No new trades around big news for the dollar: on" in rig.bot.status()
    rig.bot.news = None
    assert "No new trades around big news for the dollar: not in use" in rig.bot.status()


def test_news_further_away_or_of_another_kind_does_not_stop_a_trade(rig, defaults):
    rig.bot.news = News(fetch=lambda url, **params: calendar(
        (45, "CPI m/m", "USD", "High"), (5, "PMI", "USD", "Medium"), (5, "ECB Rate", "EUR", "High")))
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert len(rig.opened()) == 1
    rig.terminal.open_positions.clear()
    rig.bot.m = dataclasses.replace(defaults.mt5, news_minutes=60)
    rig.tick()
    assert len(rig.opened()) == 1
    rig.bot.m = dataclasses.replace(defaults.mt5, news_minutes=0)  # switched off in config.toml: not even fetched
    rig.bot.news = News(fetch=lambda url, **params: 1 / 0)
    rig.tick()
    assert len(rig.opened()) == 2 and rig.bot.news.tried == 0.0


def test_a_yes_does_not_get_a_trade_through_the_news(rig):
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.tick()
    rig.bot.news = News(fetch=lambda url, **params: calendar((-10, "FOMC Statement", "USD", "High")))
    rig.bot.news.refresh()
    assert rig.bot.command("/yes 1") == (f"Not taken (nitro {GOLD}): big news was near. You can send /yes 1 again "
                                         "until it lapses.")
    assert rig.opened() == []


def test_news_tells_what_is_due_and_shows_headlines(rig):
    assert rig.bot.command("/news") == "News is not available here."
    heads = {"gold price when:1d": feed("Gold slides - Reuters"), "bitcoin when:1d": feed("Bitcoin jumps - CoinDesk")}

    def fetch(url, **params):
        return heads[params["q"]] if params else calendar((90, "CPI m/m", "USD", "High"), (200, "PMI", "USD", "Medium"))

    rig.bot.news = News(fetch=fetch)
    said = rig.bot.command("/news")
    assert said.startswith("News for the dollar in the next three days (UTC):\n  ")
    assert " BIG: CPI m/m\n" in said and " PMI\nThe bot opens no trade from 30 minutes before to 30 minutes after" in said
    assert "\n\nGold in the headlines:\n  Gold slides - Reuters\n\nBitcoin in the headlines:\n  Bitcoin jumps - CoinDesk" in said
    assert said.endswith("The bot does not trade on them.") and said.buttons[0] == [("Outlook", "~outlook"), ("Again", "~news")]
    rig.bot.command("/off news")
    assert "The bot does not stop for news: that is switched off." in rig.bot.command("/news")
    rig.bot.news = News(fetch=lambda url, **params: feed() if params else calendar((9000, "NFP", "USD", "High")))
    said = rig.bot.command("/news")
    assert said.startswith("No news that moves the dollar much is due in the next three days.") and "headlines:" not in said
    rig.bot.command("/on news")
    rig.bot.news = News(fetch=lambda url, **params: 1 / 0)
    said = rig.bot.command("/news")
    assert said.startswith("This week's calendar of economic news could not be fetched. Until it can, the bot trades without it.")


def test_the_owner_hears_when_the_calendar_cannot_be_had(rig):
    text = [None]

    def fetch(url, **params):
        return text[0] if text[0] else 1 / 0

    rig.bot.news = News(fetch=fetch)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    rig.tick()
    told = [s for s in rig.said if s.startswith("This week's calendar of economic news could not be fetched, so for now")]
    assert len(told) == 1 and len(rig.opened()) == 1  # trading goes on without it
    text[0] = calendar((500, "NFP", "USD", "High"))
    rig.bot.news.tried = 0.0
    rig.tick()
    text[0] = None
    rig.bot.news.at = rig.bot.news.tried = 0.0  # days later it is gone again: that is said again
    rig.tick()
    assert len([s for s in rig.said if s.startswith("This week's calendar of economic news could not be fetched, so")]) == 2
    rig.said.clear()
    rig.bot.command("/off news")  # nobody who trades through news needs to hear it
    rig.bot.telegram.sent_at.clear()
    rig.tick()
    assert not any("calendar" in s for s in rig.said)


# Telegram ------------------------------------------------------------------------------


def test_a_panel_button_changes_its_own_message(rig):
    rig.tick()
    press(rig, "~settings")
    rig.tick(new_candle=False)
    panel = rig.said[-1]
    assert panel.startswith("Settings. Press one to change it.") and panel.edit == 77 and panel.buttons
    press(rig, "~profit", 78)  # a text without buttons of its own gets the way back
    rig.tick(new_candle=False)
    assert rig.said[-1].edit == 78 and rig.said[-1].buttons == [[("« Menu", "~menu")]]
    press(rig, "status", 79)  # a button of an earlier version, or one under a report: a new message
    rig.tick(new_candle=False)
    assert rig.said[-1].edit is None and "account 7 on Broker-Demo" in rig.said[-1]
    press(rig, "~pause", 80, chat="7")  # pressed in another chat
    rig.tick(new_candle=False)
    assert rig.bot.store.get("halted") == "" and rig.said[-1].edit is None
    assert all(data.startswith("~") for row in MENU for _label, data in row)
    assert [row[0][1] for row in rig.bot.command("/switches").buttons] == ["~off nitro", "~off ema", "~off gold", "~off ask", "~menu"]


def test_plain_words_are_understood_and_anything_else_gets_the_menu(rig):
    rig.tick()
    rig.type("status")
    rig.tick(new_candle=False)
    assert "account 7 on Broker-Demo" in rig.said[-1]
    rig.type("Pause please")
    rig.tick(new_candle=False)
    assert rig.bot.store.get("halted") == mt5_module.PAUSED
    rig.type("how is it going?")
    rig.tick(new_candle=False)
    assert rig.said[-1] == "I only know the commands below. Press one, or send /help." and rig.said[-1].buttons == MENU
    before = len(rig.said)
    rig.updates.append({"update_id": len(rig.updates) + 1, "message": {"chat": {"id": int(CHAT)}, "photo": []}})
    rig.type("   ")
    rig.tick(new_candle=False)
    assert len(rig.said) == before
    rig.type("/nonsense")
    rig.tick(new_candle=False)
    assert rig.said[-1].startswith("Commands:")
    for verb in mt5_module.VERBS - {"help", "on", "off"}:  # every word taken without a stroke is a command
        assert not str(rig.bot.command(f"/{verb}")).startswith("Commands:"), verb
    assert rig.bot.command("/on").startswith("Commands:") and rig.bot.command("/help").startswith("Commands:")


def test_a_message_takes_the_place_of_another():
    calls = []
    telegram = Telegram("t", "42", "[MT5] ")

    def call(method, **params):
        calls.append((method, params))
        return answers.pop(0)

    telegram.call = call
    answers = [{"ok": True}, {"ok": True}]
    telegram.send(Message("the panel", [[("A", "~a")]], edit=5))
    telegram.send("plain")
    telegram.flush()
    assert calls[0] == ("editMessageText", {"chat_id": "42", "message_id": 5, "text": "[MT5] the panel",
                                            "reply_markup": {"inline_keyboard": [[{"text": "A", "callback_data": "~a"}]]}})
    assert calls[1] == ("sendMessage", {"chat_id": "42", "text": "[MT5] plain"}) and not telegram.outbox
    # It already says so: done. It can no longer be changed: sent as a new one.
    answers = [{"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}]
    telegram.send(Message("the panel", edit=5))
    telegram.flush()
    assert not telegram.outbox and len(calls) == 3 and telegram.refusals == 0
    answers = [{"ok": False, "error_code": 400, "description": "Bad Request: message can't be edited"}, {"ok": True}]
    telegram.send(Message("the panel", [[("A", "~a")]], edit=5))
    telegram.flush()
    assert [c[0] for c in calls[3:]] == ["editMessageText", "sendMessage"] and not telegram.outbox
    assert calls[4][1]["text"] == "[MT5] the panel" and "message_id" not in calls[4][1] and "reply_markup" in calls[4][1]
    # Telegram being busy says nothing about the message: it is kept, and still an edit.
    answers = [{"ok": False, "error_code": 429, "parameters": {"retry_after": 1}}]
    telegram.send(Message("the panel", edit=5))
    telegram.flush()
    assert len(telegram.outbox) == 1 and telegram.outbox[0].edit == 5


# The account ---------------------------------------------------------------------------


def test_the_brokers_credit_is_told_apart_from_the_owners_money(rig):
    whole = rig.terminal.account
    rig.terminal.account = lambda: dataclasses.replace(whole(), credit=4_000.0)
    rig.tick()
    said = [s for s in rig.said if "broker's credit" in s]
    assert len(said) == 1 and "4,000.00 USD of this account is the broker's credit" in said[0]
    assert "your own part is 6,000.00" in said[0] and "about 1.7 times as much on your own money" in said[0]
    assert "equity 10,000.00 USD, of which 4,000.00 is the broker's credit" in rig.bot.status()
    rig.tick()
    assert len([s for s in rig.said if "broker's credit" in s]) == 1
    rig.terminal.account = lambda: dataclasses.replace(whole(), credit=10_000.0)  # nothing of the owner's is left
    rig.bot.telegram.sent_at.clear()
    rig.tick()
    assert len([s for s in rig.said if "not your money" in s]) == 1
    assert Account(1, "s", "USD", 1.0, 1.0, False, True, True).credit == 0.0


def test_the_credit_is_read_from_metatrader(monkeypatch):
    def metatrader(**more):
        info = types.SimpleNamespace(login=7, server="S", currency="USD", equity=5000.0, margin_free=4900.0, trade_mode=0,
                                     margin_mode=2, trade_allowed=True, trade_expert=True, balance=3500.0, **more)
        return types.SimpleNamespace(
            ACCOUNT_TRADE_MODE_REAL=2, ACCOUNT_MARGIN_MODE_RETAIL_HEDGING=2, initialize=lambda: True,
            account_info=lambda: info, terminal_info=lambda: types.SimpleNamespace(trade_allowed=True, connected=True))

    for more, credit in (({"credit": 1500.0}, 1500.0), ({}, 0.0), ({"credit": None}, 0.0)):  # not every build tells
        monkeypatch.setitem(sys.modules, "MetaTrader5", metatrader(**more))
        account = Terminal().account()
        assert account.credit == credit and account.equity == 5000.0 and account.hedging and not account.real
