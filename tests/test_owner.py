"""What the owner sets and asks from Telegram: sizes for gold, risk limits, the trailing stop,
why the bot did or did not trade, the big picture and the news."""

import dataclasses
import json
import sys
import threading
import time
import types
from datetime import datetime

import pytest
from test_judge import BAD, BETTER, FEW, FLAT, GOOD, Market, again, lesson, teach
from test_mt5 import CHAT, GOLD, FakeTerminal, Rig, trend

from bot import config, mt5 as mt5_module, mt5test, news as news_module, styles
from bot.mt5 import MAGIC, MENU, Mt5Bot, magic
from bot.news import Event, News
from bot.settings import AGGRESSIVE, SETTINGS
from bot.styles import AHEAD, MODERATE, SETTLED, SWING, Setup, leave, long_views, setup, view_record
from bot.telegram import Message, Telegram
from bot.terminal import TIMEFRAMES, Account, Answer, Closed, Mt5Error, Position, Terminal

RISING = [[i, 0, 0, 0, 100.0 + i * 0.1] for i in range(300)]  # longer candles that show a trend upwards


MINUTE = 30_000_000  # the minute it is in these tests, unless one of them lets time pass


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(mt5_module, "MOMENT", 0)
    monkeypatch.setattr(mt5test, "PAUSE", 0)
    monkeypatch.setattr(mt5_module, "minute", lambda: MINUTE)


@pytest.fixture
def rig(defaults, monkeypatch):
    made = Rig(defaults, monkeypatch)
    made.bot.store.set(**{"off:crypto": "1"})  # gold alone, unless a test says otherwise
    return made


def took(rig):
    return [s for s in rig.said if "took a trade" in s]


def marked(rig, command):
    """What the Yes button under a question about a setting carries, asked now: the change with its mark."""
    return f"{command} {rig.bot._tag()}{rig.bot._asked(command)}{mt5_module.minute():x}"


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


def test_settings_start_as_config_has_them_and_go_back_to_it(rig):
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
    rig.bot.m = dataclasses.replace(rig.cfg.mt5, max_trade_risk=0.02, gold_lots=0.3, trail_always=True)
    rig.bot.store.set(**{"set:trail_always": ""})
    assert s.get("max_trade_risk") == 0.02 and s.get("gold_lots") == 0.1 and s.on("trail_always")
    assert s.reset() == {"gold_lots": 0.1} and s.changed() == {} and s.get("gold_lots") == 0.3


def test_new_settings_in_config_are_checked(tmp_path):
    def load(text):
        path = tmp_path / "config.toml"
        path.write_text(f"[mt5]\n{text}\n")
        return config.load(path).mt5

    assert load("gold_lots = 0.1\ntrail_always = true").trail_always is True
    assert (load("").size, load("").trail_tight) == (1.0, False) and load("size = 3\ntrail_tight = true").size == 3.0
    assert load("size = 3\ntrail_tight = true").trail_tight is True and (load("size = 0.1").size, load("size = 10").size) == (0.1, 10)
    assert load("gold_lots = 0.1").gold_lots == 0.1 and load("").news_minutes == 30 and load("").risk_swing == 0.01
    # The fast style has lost money in every test, so it no longer has the biggest share.
    assert load("").risk_nitro == 0.01 and load("risk_nitro = 0.02").risk_nitro == 0.02
    assert load("").demo_preset == "aggressive" and load('demo_preset = ""').demo_preset == ""
    for text, wrong in (("trail_always = 1", "trail_always must be true or false"), ("gold_lots = 11", "gold_lots"),
                        ("gold_lots_strong = -1", "gold_lots"), ("max_trade_risk = 0.3", "max_trade_risk"),
                        ("size = 0", "size must be between 0.1 and 10"), ("size = 11", "size must be"),
                        ("trail_tight = 1", "trail_tight must be true or false"),
                        ("max_trade_risk = 0", "max_trade_risk"), ("news_minutes = 500", "news_minutes"),
                        ("news_minutes = 1.5", "news_minutes must be a whole number"),
                        ("risk_swing = 0.2", "each risk"), ('demo_preset = "wild"', "demo_preset must be"),
                        ("demo_preset = true", "demo_preset must be text")):
        with pytest.raises(config.ConfigError, match=wrong):
            load(text)


def test_settings_are_changed_with_buttons_and_a_yes_where_more_can_be_lost(rig):
    rig.tick()
    panel = rig.bot.command("/settings")
    assert "All are as in config.toml." in panel and len(panel.buttons) == len(SETTINGS) + 3
    assert panel.buttons[0] == [("Gold lots: sized by risk", "~set gold_lots")]
    assert panel.buttons[2:4] == [[("Size of every trade: x1", "~set size")],
                                  [("Most one trade may lose: 5%", "~set max_trade_risk")]]
    one = rig.bot.command("/set max_trade_risk")
    assert one.startswith("Most one trade may lose: 5% (500.00 USD now)\nNo single trade may lose more")
    assert one.buttons == [[("2%", "~set max_trade_risk 0.02"), ("* 5%", "~set max_trade_risk 0.05"),
                            ("10%", "~set max_trade_risk 0.1")], [("« Settings", "~settings")]]
    ask = rig.bot.command("/set max_trade_risk 0.1")
    assert "from 5% to 10% (1,000.00 USD now)" in ask and rig.bot.s.get("max_trade_risk") == 0.05
    assert ask.buttons == [[("Yes, change it", "~" + marked(rig, "set max_trade_risk 0.1 yes")), ("No", "~settings")]]
    assert rig.bot.command("/set max_trade_risk 0.1 no").buttons == ask.buttons and rig.bot.s.changed() == {}
    done = rig.bot.command("/set max_trade_risk 0.1 yes")
    assert rig.bot.s.get("max_trade_risk") == 0.1 and done.startswith("Most one trade may lose is now: 10%.")
    assert "Not as in config.toml: most one trade may lose. That counts until you take it back, or" in done
    assert done.buttons[3] == [("Most one trade may lose: 10%", "~set max_trade_risk")]
    lower = rig.bot.command("/set max_trade_risk 2%")  # less to lose needs no yes
    assert rig.bot.s.get("max_trade_risk") == 0.02 and lower.startswith("Most one trade may lose is now: 2%.")
    assert rig.bot.command("/set trail_always on").startswith("Trailing stop on every trade is now: on.")
    assert rig.bot.command("/set trail_always").buttons[0] == [("off", "~set trail_always 0"), ("* on", "~set trail_always 1")]
    assert rig.bot.command("/set lots 1").startswith("I do not know the setting lots.")
    refused = rig.bot.command("/set max_trade_risk 50%")
    assert refused.startswith("Most one trade may lose was not changed: it must be between 0.5% and 20%.")
    assert rig.bot.s.get("max_trade_risk") == 0.02 and rig.bot.command("/set").startswith("Settings. Press one")
    assert "Changed settings: most one trade may lose 2%, trailing stop on every trade on" in rig.bot.status()
    assert "Changed settings" not in rig.bot.status(switches=False)


def test_the_size_of_every_trade_is_a_setting(rig):
    rig.tick()
    one = rig.bot.command("/set size")
    assert one.startswith("Size of every trade: x1 (0.5% to 2% of the account on a trade)\nEach style risks a share")
    assert "config.toml says: x1. To type a value of your own: /set size 2.5" in one
    assert one.buttons[0] == [("* x1", "~set size 1"), ("x2", "~set size 2"), ("x3", "~set size 3"),
                              ("x5", "~set size 5")]
    ask = rig.bot.command("/set size x2")  # more to lose: asked back
    assert ask.startswith("Size of every trade: from x1 to x2 (1% to 4% of the account on a trade).\nThat can lose "
                          "more money than now. Change it?") and rig.bot.s.get("size") == 1.0
    assert ask.buttons == [[("Yes, change it", "~" + marked(rig, "set size 2 yes")), ("No", "~settings")]]
    assert rig.bot.command("/set size 2 yes").startswith("Size of every trade is now: x2.")
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert [s[3] for s in rig.opened()] == [2.0]  # twice the 2% that this style risks here
    assert "risk about 400.00 USD (4.0% of the account)" in took(rig)[0]
    # However big, no trade loses more than one trade may: 5% here.
    assert "from x2 to x5 (2.5% to 5% of the account on a trade)" in rig.bot.command("/set size 5")
    rig.bot.command("/set size 5 yes")
    rig.terminal.open_positions.clear()
    rig.tick()
    assert [s[3] for s in rig.opened()] == [2.0, 2.5] and "risk about 500.00 USD (5.0% of the account)" in took(rig)[1]
    # Less needs no yes, and a half is a size too.
    assert rig.bot.command("/set size 0.5").startswith("Size of every trade is now: x0.5.")
    rig.terminal.open_positions.clear()
    rig.tick()
    assert [s[3] for s in rig.opened()][-1] == 0.5
    assert "from x0.5 to x10 (5% of the account on a trade)" in rig.bot.command("/set size 10")
    assert rig.bot.command("/set size 50").startswith(
        "Size of every trade was not changed: it must be between x0.1 and x10.")
    assert rig.bot.command("/set size big").startswith('Size of every trade was not changed: "big" is not a number.')
    assert rig.bot.command("/set size 1_0").startswith('Size of every trade was not changed: "1_0" is not a number.')
    for typed in ("5%", "3%x", "x3%", "%3"):  # a share of the account is what the limits are set in
        assert rig.bot.command(f"/set size {typed}").startswith(
            "Size of every trade was not changed: it is a number of times, such as x3, and no share of the account.")
    assert rig.bot.command("/set gold_lots 0.1%").startswith(
        "Gold lots was not changed: it is a number of lots, such as 0.10, and no share of the account.")
    assert rig.bot.command("/set max_trade_risk 4%").startswith("Most one trade may lose is now: 4%.")
    assert rig.bot.command("/set max_trade_risk 4%%").startswith('Most one trade may lose is now: 4%.')
    assert rig.bot.command("/set max_trade_risk %4").startswith('Most one trade may lose was not changed: "%4" is not')
    rig.bot.command("/set max_trade_risk 5%")
    assert rig.bot.s.get("size") == 0.5 and "Changed settings: size of every trade x0.5" in rig.bot.status()
    for typed in ("3", "x3", "3x", "\u00d73", "X 3"):
        assert rig.bot.s.read("size", typed) == 3.0


def test_the_size_counts_for_a_style_that_has_not_made_money_on_gold_too(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(FLAT), moderate=lesson(GOOD))
    upwards(rig)
    rig.bot.s.set("gold_lots", 3.0)
    rig.bot.s.set("max_trade_risk", 0.2)
    rig.bot.s.set("max_open_risk", 0.5)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert [s[3] for s in rig.opened()] == [1.0]  # what its 2% of the account gives, not the 3 lots
    rig.bot.s.set("size", 2.0)
    rig.terminal.open_positions.clear()
    rig.tick()
    assert [s[3] for s in rig.opened()] == [1.0, 2.0]
    rig.bot.s.set("size", 5.0)  # and never more than the size that was chosen for gold
    rig.terminal.open_positions.clear()
    rig.tick()
    assert [s[3] for s in rig.opened()] == [1.0, 2.0, 3.0]
    # A style that made money there trades the size chosen for gold, whatever this is.
    rig.terminal.open_positions.clear()
    rig.bot.s.set("size", 1.0)
    rig.plans = {"moderate": Setup(1, 2.0, 0)}
    rig.tick()
    assert [s[3] for s in rig.opened()][-1] == 3.0


def test_aggressive_gold_is_shown_first_and_switched_on_with_a_yes(rig):
    rig.tick()
    shown = rig.bot.command("/mode aggressive")
    assert rig.bot.s.changed() == {} and "  Gold lots: 0.10\n  Gold lots for a strong case: 0.15\n" in shown
    assert "  Most all open trades may lose: 15% (1,500.00 USD now)" in shown and "REAL" not in shown
    assert shown.buttons == [[("Yes, switch it on", "~" + marked(rig, "mode aggressive yes")), ("No", "~settings")]]
    on = rig.bot.command("/mode aggressive yes")
    assert rig.bot.s.changed() == {k: v for k, v in AGGRESSIVE.items() if k != "max_trade_risk"}
    assert rig.bot.s.on("trail_always") and (rig.bot.s.get("gold_lots"), rig.bot.s.get("gold_lots_strong")) == (0.10, 0.15)
    assert on.startswith(f"Aggressive gold is on.\nWhat a trade on {GOLD} would be right now")
    assert on.buttons[0] == [("Gold lots: 0.10", "~set gold_lots")]
    asked = rig.bot.command("/mode config")  # how big gold sized by risk would be is not known here: that asks
    assert asked.startswith("As in config.toml would raise:\n  Gold lots: from 0.10 to sized by risk\n") and rig.bot.s.changed()
    back = rig.bot.command("/mode config yes")
    assert rig.bot.s.changed() == {} and back.startswith("All settings are as in config.toml again.")
    assert rig.bot.command("/mode config").startswith("Settings.") and rig.bot.command("/mode").startswith("Settings.")
    rig.bot.s.set("max_trade_risk", 0.02)  # what the bigger size comes to is told with the limit that comes along
    assert "  Size of every trade: x3 (1.5% to 5% of the account on a trade)\n" in rig.bot.command("/mode aggressive")
    rig.terminal.real = True
    rig.tick(new_candle=False)
    assert "This is a REAL account." in rig.bot.command("/mode aggressive")


def test_a_demo_account_that_an_earlier_version_set_up_gets_what_was_added_since(defaults, monkeypatch):
    earlier = {n: v for n, v in AGGRESSIVE.items() if n not in ("size", "max_trade_risk")}

    def start(settings, shipped=True, **account):
        """A bot that finds the account as the version before left it, with these settings."""
        rig = Rig(defaults, monkeypatch, shipped=shipped)
        for name, value in account.items():
            setattr(rig.terminal, name, value)
        rig.bot.store.set(account="7@Broker-Demo", preset="7@Broker-Demo")
        for name, value in settings.items():
            rig.bot.s.set(name, value)
        rig.tick()
        return rig, [s for s in rig.said if s.startswith("New in the Aggressive gold settings")]

    rig, told = start(earlier)
    assert rig.bot.s.get("size") == 3.0 and told == [
        "New in the Aggressive gold settings that this demo account runs with: size of every trade x3 (1.5% to 3% "
        "of the account on a trade). The sizes chosen for gold stay the most a gold trade can be. No real money "
        "is at risk here, and /settings changes it back."]
    assert told[0].buttons == [[("Settings", "settings"), ("What a gold trade would be now", "sizes")]]
    assert not any("starts with the Aggressive gold settings" in s for s in rig.said)
    # Once: taken back, it stays taken back, also after the bot is started again.
    assert rig.bot.command("/set size 1").startswith("Size of every trade is now: x1.")
    rig.tick()
    again = Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram)
    again.tick()
    assert again.s.get("size") == 1.0 and sum(s.startswith("New in the Aggressive") for s in rig.said) == 1
    # Not where the owner has chosen otherwise since, or has taken those settings back.
    for settings in ({**earlier, "gold_lots": 0.2}, {**earlier, "trail_always": 0.0}, {}, {**earlier, "size": 2.0}):
        rig, told = start(settings)
        assert rig.bot.s.get("size") == settings.get("size", 1.0) and told == []
    # Nor on a real account, in a competition, or where config.toml keeps the bot from it.
    for shipped, account in ((True, {"real": True}), (True, {"contest": True}), (False, {})):
        rig, told = start(earlier, shipped, **account)
        assert rig.bot.s.get("size") == 1.0 and told == []


def test_who_gets_the_size_for_gold_is_said_as_the_switches_stand(rig, tmp_path):
    rig.tick()
    weighed = ("\nThe sizes for gold count in full for the styles that made money on gold in the backtest (/lessons). "
               "The others trade what their share of the account gives, or the broker's smallest size. Every trade is "
               "cut whenever it could lose more than one trade may. Bigger sizes win and lose faster")
    every = ("\nThe argument about each trade is switched off (/off judge), so the sizes for gold count in full for "
             "every style. Every trade is cut whenever it could lose more than one trade may. Bigger sizes win")
    assert "\nNo backtest is kept here, so the sizes for gold count in full for every style. Every trade is cut" in (
        rig.bot.command("/mode aggressive"))
    teach(rig, tmp_path, nitro=lesson(FLAT))
    assert weighed in rig.bot.command("/mode aggressive")
    off = rig.bot.command("/off judge")
    assert "Your size for gold" not in off  # none was chosen
    assert every in rig.bot.command("/mode aggressive") and weighed not in rig.bot.command("/mode aggressive")
    assert "With /off judge it counts for every style." in rig.bot.command("/set gold_lots")
    # Switching the argument off or on changes who trades the size that was chosen, and says so.
    rig.bot.command("/on judge")
    rig.bot.s.set("gold_lots", 0.3)
    off = rig.bot.command("/off judge")
    assert off.startswith("Switched off: judge\n") and off.endswith(
        "\nYour size for gold, 0.3 lots, now counts in full for every style, also for one that has not made money "
        "in the backtest. /sizes")
    assert rig.bot.command("/on judge").endswith(
        "\nYour size for gold, 0.3 lots, counts in full again only for the styles that made money on gold in the "
        "backtest. /sizes")
    assert "Your size for gold" not in rig.bot.command("/off news") + rig.bot.command("/on news")
    rig.bot.study = None  # where no backtest is kept, the switch changes nothing about it
    assert "Your size for gold" not in rig.bot.command("/off judge")


def test_a_smaller_size_for_gold_is_explained_where_the_room_is_small_too(rig, tmp_path):
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)  # candles of 2.0 from high to low
    teach(rig, tmp_path, nitro=lesson(FLAT), moderate=lesson(GOOD))
    upwards(rig)
    rig.bot.s.set("gold_lots", 2.0)
    # Another trade uses 450 of the 600 USD that all open trades may lose together.
    rig.terminal.open_positions += [Position(5, "EURUSD", 1, 2.25, 100.0, 98.0, 0.0, MAGIC + 2, 10**9)]
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert [s[3] for s in rig.opened()] == [0.75]
    assert ("\n1 lots would risk 200.00 USD, and the limit for all open trades leaves 150.00, so it is 0.75.\n"
            "Smaller than your 2 lots: the backtest has not shown that NITRO makes money on "
            f"{GOLD}. /lessons\n") in took(rig)[-1]
    rig.terminal.open_positions.pop()
    said = rig.bot.command("/sizes")
    assert ("NITRO: stop-loss about 3.00 away. 0.5 lots, which lose 150.00 USD (1.5%) at the stop-loss (0.66 lots "
            "would risk 198.00 USD, and the limit for all open trades leaves 150.00, so it is 0.5)\n") in said
    assert "MODERATE: stop-loss about 5.00 away. no trade: the open trades use up the risk the account may" in said
    # Every style that trades less than the 2 lots because of the backtest is named: also where one
    # that made money would get no trade at all in this room.
    assert "\nSmaller than your 2 lots: NITRO, SNIPER, EMA, SWING. Your size counts in full" in said
    # A style that gets no trade at all is not named, and nor is one whose smallest trade is all that
    # the size chosen allows: nothing was held back there.
    rig.terminal.open_positions[:] = [Position(5, "EURUSD", 1, 2.95, 100.0, 98.0, 0.0, MAGIC + 2, 10**9)]
    said = rig.bot.command("/sizes")
    assert said.count("no trade: the open trades use up the risk") == 5 and "Smaller than" not in said
    rig.bot.s.set("gold_lots", 0.01)
    rig.terminal.open_positions.clear()
    assert "Smaller than" not in rig.bot.command("/sizes")


def test_nothing_is_said_about_the_backtest_where_the_smallest_trade_is_what_was_chosen(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(FLAT))
    upwards(rig)
    rig.bot.s.set("gold_lots", 0.01)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert [s[3] for s in rig.opened()] == [0.01] and "Smaller than" not in took(rig)[-1]


def test_going_back_to_config_says_what_a_strong_case_is_now(rig):
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)
    rig.bot.m = rig.bot.s.m = dataclasses.replace(rig.cfg.mt5, gold_lots=0.1, gold_lots_strong=0.15)
    rig.tick()
    assert rig.bot.command("/set gold_lots 0 yes").startswith("Gold lots is now: sized by risk.")
    # Not in use while gold is sized by risk, so it is not asked about.
    assert rig.bot.command("/set gold_lots_strong 0.2").startswith("Gold lots for a strong case is now: 0.20.")
    asked = rig.bot.command("/mode config")
    # The 0.20 is kept and not in use, so a strong case goes from a size by risk to 0.15 lots, not "from 0.20".
    assert asked.startswith("As in config.toml would raise:\n  Gold lots: from sized by risk to 0.10\n"
                            "  Gold lots for a strong case: from sized by risk to 0.15\nThat can lose more")
    rig.bot.command("/set gold_lots 0.05 yes")
    asked = rig.bot.command("/mode config")
    assert "  Gold lots: from 0.05 to 0.10\n" in asked and "strong case" not in asked  # 0.20 to 0.15 raises nothing
    rig.bot.command("/set gold_lots_strong 0.12")
    assert "  Gold lots for a strong case: from 0.12 to 0.15\n" in rig.bot.command("/mode config")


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
    # config.toml's 6% leaves 100 for the second: a fifth of its size, and that is no trade.
    assert [s[3] for s in rig.opened()] == [2.5] and rig.bot.tally["moderate"]["ends"] == {mt5_module.ROOM: 1}
    rig.bot.s.set("max_open_risk", 0.0749)  # a little less than half of it
    rig.tick()
    assert len(rig.opened()) == 1
    rig.bot.s.set("max_open_risk", 0.075)  # 250 are left: half of it
    rig.tick()
    assert [s[3] for s in rig.opened()] == [2.5, 1.25]
    assert "and the limit for all open trades leaves 250.00, so it is 1.25" in took(rig)[1]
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


def test_no_trade_is_bigger_than_the_biggest_that_the_broker_allows(rig):
    rig.terminal.volume_max = 0.3
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()  # sized by risk: 1% of 10,000 USD at 200 USD a lot would be 0.5 lots
    rig.terminal.open_positions.clear()
    rig.bot.s.set("gold_lots", 2.0)
    rig.tick()
    assert [s[3] for s in rig.opened()] == [0.3, 0.3]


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


def test_the_size_chosen_for_gold_is_in_full_for_the_styles_that_made_money_there(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(FLAT), moderate=lesson(GOOD), ema=lesson(FEW))
    upwards(rig)
    for name, value in (("gold_lots", 2.0), ("gold_lots_strong", 2.4), ("max_open_risk", 0.15)):
        rig.bot.s.set(name, value)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0), "moderate": Setup(1, 2.0, 0), "ema": Setup(1, 2.0, 0)}
    rig.tick()
    # Nitro showed no clear profit and ema had too few trades to tell: both trade what their share gives.
    # Moderate made money and trades with the longer trend, which is a strong case.
    assert [(s[6] - MAGIC, s[3]) for s in rig.opened()] == [(4, 0.5), (1, 1.0), (2, 2.4)]
    ema, nitro, moderate = took(rig)
    assert ("risk about 200.00 USD (2.0% of the account)\nSmaller than your 2 lots: the backtest has not shown that "
            f"NITRO makes money on {GOLD}. /lessons\nBull: goes with the longer trend\n") in nitro
    assert "Smaller than your 2 lots: the backtest has not shown that EMA makes" in ema
    assert "Smaller than" not in moderate and "The case is strong, so it asked for the bigger size." in moderate
    # A style that was never tested is asked about, at its share as well, and the question says why.
    rig.terminal.open_positions.clear()
    rig.plans = {"sniper": Setup(1, 2.0, 6.0)}
    rig.tick()
    assert "SNIPER asks: BUY 0.25 " in rig.said[-1] and (
        "risk about 50.00 USD (0.5% of the account)\nSmaller than your 2 lots: the backtest has not shown that "
        f"SNIPER makes money on {GOLD}. /lessons\nBear: not tested on {GOLD}") in rig.said[-1]
    # Without the argument about each trade nothing is weighed, and the size is for every style.
    rig.bot.store.set(**{"off:judge": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert [s[3] for s in rig.opened()][-1] == 2.0 and "Smaller than" not in took(rig)[-1]
    # And where no size was chosen there is nothing to say about it.
    rig.bot.store.set(**{"off:judge": ""})
    rig.bot.s.set("gold_lots", 0.0)
    rig.terminal.open_positions.clear()
    rig.tick()
    assert [s[3] for s in rig.opened()][-1] == 1.0 and "Smaller than" not in took(rig)[-1]


def test_no_style_trades_more_gold_than_the_size_chosen(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(FLAT))
    upwards(rig)
    rig.bot.s.set("gold_lots", 0.1)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    # Its share of this account would be a whole lot. The size that was chosen is the most for every style.
    assert [s[3] for s in rig.opened()] == [0.1] and "Smaller than" not in took(rig)[-1]
    assert "Smaller than" not in rig.bot.command("/sizes")


def test_a_style_that_has_not_made_money_takes_the_smallest_trade_without_asking(rig, tmp_path):
    rig.terminal.volume_min = 1.5  # nitro's share of this account is 1 lot
    teach(rig, tmp_path, nitro=lesson(FLAT))
    upwards(rig)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.opened() == [] and "NITRO asks: BUY 1.5 " in rig.said[-1] and (
        "It asks because the smallest trade the broker allows risks 300.00 USD, more than the 200.00 this style may."
    ) in rig.said[-1]
    # With a size chosen for gold that is bigger than this, there is nothing to ask.
    rig.bot.s.set("gold_lots", 2.0)
    rig.tick()
    assert [s[3] for s in rig.opened()] == [1.5]
    assert ("risk about 300.00 USD (3.0% of the account)\nSmaller than your 2 lots: the backtest has not shown that "
            f"NITRO makes money on {GOLD}. /lessons") in took(rig)[-1]
    # A size chosen below the smallest trade is the owner's to say, as it is for every style.
    rig.terminal.open_positions.clear()
    rig.bot.s.set("gold_lots", 1.0)
    rig.tick()
    assert len(rig.opened()) == 1 and "NITRO asks: BUY 1.5 " in rig.said[-1] and (
        "It asks because the smallest trade the broker allows is 1.5 lots, more than the 1 you set.") in rig.said[-1]
    # And beyond what one trade may lose it is left.
    rig.bot.s.set("gold_lots", 2.0)
    rig.bot.s.set("max_trade_risk", 0.02)
    rig.tick()
    assert len(rig.opened()) == 1 and "NITRO skipped a signal" in rig.said[-1] and (
        "the smallest trade the broker allows would risk 300.00 USD, and one trade may lose at most 200.00"
    ) in rig.said[-1]


def test_a_yes_takes_the_size_that_the_evidence_gave_when_it_was_asked(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(FLAT))
    upwards(rig)
    rig.bot.s.set("gold_lots", 2.0)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.tick()
    assert "NITRO asks: BUY 1 " in rig.said[-1]
    assert "risk about 200.00 USD (2.0% of the account)\nSmaller than your 2 lots" in rig.said[-1]
    teach(rig, tmp_path, nitro=lesson(GOOD))  # a new backtest says that it made money: the question stays as it was put
    assert rig.bot.command("/yes 1") == f"Taking it: nitro {GOLD}."
    assert [s[3] for s in rig.opened()] == [1.0]
    # The trade says it as the question's reason: what the backtest says today may be something else.
    assert took(rig)[-1].endswith("(2.0% of the account)\nSmaller than your 2 lots, as the question said: the backtest "
                                  f"had not shown that NITRO makes money on {GOLD}. /lessons")
    assert f"Smaller than your 2 lots: the backtest has not shown that NITRO makes money on {GOLD}." in rig.said[-2]
    rig.terminal.open_positions.clear()
    rig.tick()
    assert "NITRO asks: BUY 2 " in rig.said[-1] and "risk about 400.00 USD (4.0% of the account)\nBull" in rig.said[-1]
    teach(rig, tmp_path, nitro=lesson(FLAT))
    assert rig.bot.command("/yes 2") == f"Taking it: nitro {GOLD}."
    assert [s[3] for s in rig.opened()] == [1.0, 2.0] and "Smaller than" not in took(rig)[-1]


def test_sizes_names_the_styles_that_trade_less_than_the_size_chosen(rig, tmp_path):
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)  # candles of 2.0 from high to low
    teach(rig, tmp_path, nitro=lesson(FLAT), moderate=lesson(GOOD), sniper=lesson(GOOD), ema=lesson(BAD))
    rig.tick()
    assert "Smaller than" not in rig.bot.command("/sizes")  # no size was chosen
    rig.bot.s.set("gold_lots", 2.0)
    rig.bot.s.set("gold_lots_strong", 3.0)
    said = rig.bot.command("/sizes")
    assert "NITRO: stop-loss about 3.00 away. 0.66 lots, which lose 198.00 USD (2.0%) at the stop-loss\n" in said
    assert ("MODERATE: stop-loss about 5.00 away. 1 lots, which lose 500.00 USD (5.0%) at the stop-loss (2 lots would "
            "risk 1,000.00 USD, and one trade may lose at most 500.00, so it is 1)") in said
    assert said.endswith(
        "\nA strong case asks for 3 lots, cut in the same way, and is taken as a usual one where the room is too "
        "small for that.\nSmaller than your 2 lots: NITRO, EMA, SWING. Your size counts in full for a style once the "
        "backtest shows that it made money on gold (/lessons). Until then it trades what its share of the account "
        "gives, or the broker's smallest size.")
    teach(rig, tmp_path, **{name: lesson(GOOD) for name in styles.STYLES})
    said = rig.bot.command("/sizes")
    assert "Smaller than" not in said and "NITRO: stop-loss about 3.00 away. 1.66 lots" in said
    teach(rig, tmp_path, **{name: lesson(BAD) for name in styles.STYLES})
    rig.bot.store.set(**{"off:judge": "1"})
    said = rig.bot.command("/sizes")
    assert "Smaller than" not in said and "NITRO: stop-loss about 3.00 away. 1.66 lots" in said


def test_going_back_to_risk_asks_where_a_trade_would_be_bigger_whatever_the_backtest_says(rig, tmp_path):
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)
    unproven = {name: lesson(FLAT) for name in styles.STYLES}
    teach(rig, tmp_path, **unproven)
    rig.tick()
    rig.bot.s.set("gold_lots", 0.01)
    # The size that was chosen is the most for every style, so that a size by risk is a bigger trade here.
    assert rig.bot.command("/set gold_lots 0") == ("Gold lots: from 0.01 to sized by risk (up to 0.66 lots today).\n"
                                                   "That can lose more money than now. Change it?")
    # Where every style trades its share as it is, nothing gets bigger.
    rig.bot.s.set("gold_lots", 5.0)
    assert rig.bot.command("/set gold_lots 0").startswith("Gold lots is now: sized by risk.")
    # A size is asked about whoever trades it in full today: tomorrow's backtest may give it to a style.
    assert rig.bot.command("/set gold_lots 0.5") == ("Gold lots: from sized by risk to 0.50.\n"
                                                     "That can lose more money than now. Change it?")


def test_a_demo_account_starts_with_aggressive_gold_and_a_real_one_never(defaults, monkeypatch, tmp_path):
    def told(rig):
        return [s for s in rig.said if "starts with the Aggressive gold settings" in s]

    rig = Rig(defaults, monkeypatch, shipped=True)
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)
    teach(rig, tmp_path, crypto=True)
    rig.tick()
    # All of them but the most that one trade may lose, which is 5% as it is.
    assert rig.bot.s.changed() == {n: v for n, v in AGGRESSIVE.items() if n != "max_trade_risk"}
    assert len(told(rig)) == 1 and told(rig)[0].startswith(
        "This is a demo account, so the bot starts with the Aggressive gold settings: gold lots 0.10, gold lots for "
        "a strong case 0.15, size of every trade x3, most one trade may lose 5%, most all open trades may lose 15%, "
        "stop for the day after losing 10%, stop altogether after falling 30%, trailing stop on every trade on. The "
        "sizes for gold count "
        "in full for the styles that made money on gold in the backtest (/lessons). The others trade what their "
        "share of the account gives, or the broker's smallest size. No real money is at risk here.")
    assert told(rig)[0].buttons == [[("Settings", "settings"), ("What a gold trade would be now", "sizes")]]
    rig.bot.command("/set size 1")  # set back at once, the size stays as the owner has it
    rig.tick()
    assert rig.bot.s.get("size") == 1.0 and not any(s.startswith("New in the Aggressive") for s in rig.said)
    rig.bot.command("/set size 3 yes")
    rig.tick()
    assert len(told(rig)) == 1
    # Taken back, it stays taken back, also after the bot is started again.
    assert rig.bot.command("/mode config").endswith("Change it?")  # on this account sizing by risk is the bigger trade
    assert rig.bot.command("/mode config yes").startswith("All settings are as in config.toml again.")
    rig.tick()
    again = Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram)
    again.tick()
    assert again.s.changed() == {} and len(told(rig)) == 1
    # Another demo account begins the same way.
    rig.terminal.login = 8
    again.tick()
    assert again.s.get("gold_lots") == 0.1 and again.s.on("trail_always") and len(told(rig)) == 2
    # A real one begins as config.toml has it, and is told that the other account's settings are gone.
    rig.terminal.login, rig.terminal.real = 9, True
    again.tick()
    assert again.s.changed() == {} and len(told(rig)) == 2
    assert any("changed for the other account are back to those in config.toml: gold lots, " in s for s in rig.said)
    # So does an account in a competition, which is neither.
    rig.terminal.login, rig.terminal.real, rig.terminal.contest = 10, False, True
    again.tick()
    assert again.s.changed() == {} and len(told(rig)) == 2
    # Back on the first demo account, which once took it back: it is a new start there. With the
    # argument about each trade switched off, the message says who gets these sizes then.
    again.study = rig.bot.study
    again.command("/off judge")
    rig.terminal.login, rig.terminal.contest = 7, False
    again.tick()
    assert again.s.get("gold_lots") == 0.1 and len(told(rig)) == 3
    assert ("trailing stop on every trade on. The argument about each trade is switched off (/off judge), so the "
            "sizes for gold count in full for every style. No real money is at risk here.") in told(rig)[2]
    rig.terminal.login, again.study = 11, None  # a bot that keeps no backtest
    again.tick()
    assert ("on. No backtest is kept here, so the sizes for gold count in full for every style. No real "
            "money") in told(rig)[3]


def test_a_demo_account_keeps_what_its_owner_chose_before(defaults, monkeypatch):
    rig = Rig(defaults, monkeypatch, shipped=True)
    rig.bot.s.set("max_open_risk", 0.1)  # from a version before this one
    rig.tick()
    rig.tick()
    assert rig.bot.s.changed() == {"max_open_risk": 0.1} and not any("Aggressive gold" in s for s in rig.said)
    # Nor is anything set where config.toml says to start a demo account like a real one.
    without = dataclasses.replace(defaults, mt5=dataclasses.replace(defaults.mt5, demo_preset=""))
    plain = Rig(without, monkeypatch, shipped=True)
    plain.tick()
    assert plain.bot.s.changed() == {} and not any("Aggressive gold" in s for s in plain.said)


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
    assert rig.bot.command("/yes") == ("Which one? Questions 1, 2, 3, 4 are open. Press the button under the question, "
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
    assert ("A strong case asks for 3 lots, cut in the same way, and is taken as a usual one where the room is too "
            "small for that.") in said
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


def test_sizes_and_a_signal_agree_when_the_open_trades_leave_little_room(rig):
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)
    rig.tick()
    # A trade that could lose 540 of the 600 that all open trades may lose together.
    rig.terminal.open_positions.append(Position(5, "BTCUSD", 1, 2.7, 100.0, 98.0, 0.0, MAGIC + 2, 10**9))
    said = rig.bot.command("/sizes")
    # 60 is less than half of what nitro, moderate, ema and swing would risk: for them that is no room at all.
    assert "NITRO: stop-loss about 3.00 away. no trade: the open trades use up the risk the account may carry" in said
    assert "MODERATE: stop-loss about 5.00 away. 0.12 lots, which lose 60.00 USD (0.6%) at the stop-loss" in said
    assert "SNIPER: stop-loss about 4.00 away. 0.12 lots, which lose 48.00 USD (0.5%) at the stop-loss" in said
    rig.terminal.open_positions[0] = Position(5, "BTCUSD", 1, 2.76, 100.0, 98.0, 0.0, MAGIC + 2, 10**9)  # 48 are left
    said = rig.bot.command("/sizes")
    assert "MODERATE: stop-loss about 5.00 away. no trade: the open trades use up the risk" in said
    assert "SNIPER: stop-loss about 4.00 away. 0.12 lots, which lose 48.00 USD (0.5%) at the stop-loss" in said
    rig.bars = rig.terminal.bars = lambda s, tf, n: [[rig.candle, 100, 101, 99, 100.0]]
    rig.plans = {"moderate": Setup(1, 5.0, 0), "sniper": Setup(1, 4.0, 12.0)}
    rig.tick()
    assert [(o[1], o[3]) for o in rig.opened()] == [(GOLD, 0.12)] and "SNIPER took a trade" in took(rig)[0]
    assert rig.bot.tally["moderate"]["ends"] == {mt5_module.ROOM: 1}
    assert not any("MODERATE skipped" in s for s in rig.said)  # only /why tells, for a style that trades the movers too


def test_the_room_is_measured_against_the_trade_as_one_trades_limit_leaves_it(rig):
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)
    rig.tick()
    rig.bot.s.set("max_trade_risk", 0.005)  # 50, where nitro's share is 200: its trade is 0.16 lots, 48
    assert "NITRO: stop-loss about 3.00 away. 0.16 lots, which lose 48.00 USD" in rig.bot.command("/sizes")
    # 90 of the 600 are left: nearly twice that trade, if less than half of nitro's share.
    rig.terminal.open_positions.append(Position(5, "BTCUSD", 1, 2.55, 100.0, 98.0, 0.0, MAGIC + 2, 10**9))
    assert "NITRO: stop-loss about 3.00 away. 0.16 lots, which lose 48.00 USD" in rig.bot.command("/sizes")
    rig.terminal.open_positions[0] = Position(5, "BTCUSD", 1, 2.875, 100.0, 98.0, 0.0, MAGIC + 2, 10**9)  # 25: half of it
    assert "NITRO: stop-loss about 3.00 away. 0.08 lots, which lose 24.00 USD" in rig.bot.command("/sizes")
    rig.terminal.open_positions[0] = Position(5, "BTCUSD", 1, 2.88, 100.0, 98.0, 0.0, MAGIC + 2, 10**9)  # 24: less
    assert "NITRO: stop-loss about 3.00 away. no trade: the open trades use up the risk" in rig.bot.command("/sizes")


def test_a_strong_case_without_room_for_its_size_is_taken_as_a_usual_one(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD))
    upwards(rig)
    rig.bot.s.set("gold_lots", 0.10)
    rig.bot.s.set("gold_lots_strong", 0.15)
    rig.tick()
    # 18 of the 600 are left, 0.06 lots with a stop-loss 3.00 away: less than half of 0.15, more than half of 0.10.
    rig.terminal.open_positions.append(Position(5, "BTCUSD", 1, 2.91, 100.0, 98.0, 0.0, MAGIC + 2, 10**9))
    rig.plans = {"nitro": Setup(1, 3.0, 6.0)}
    rig.tick()
    assert [o[3] for o in rig.opened()] == [0.06]
    said = took(rig)[-1]
    assert "0.1 lots would risk 30.00 USD, and the limit for all open trades leaves 18.00, so it is 0.06." in said
    assert "bigger size" not in said and "goes with the longer trend" in said
    # With room for half of the bigger size it is that one, cut: 24 are left, 0.08 lots.
    rig.terminal.open_positions[:] = [Position(5, "BTCUSD", 1, 2.88, 100.0, 98.0, 0.0, MAGIC + 2, 10**9)]
    rig.tick()
    assert [o[3] for o in rig.opened()] == [0.06, 0.08] and "The case is strong, so it asked for the bigger size." in took(rig)[-1]
    assert "0.15 lots would risk 45.00 USD, and the limit for all open trades leaves 24.00, so it is 0.08." in took(rig)[-1]
    # And with room for neither, there is no trade: 14 are left, 0.04 lots.
    rig.terminal.open_positions[:] = [Position(5, "BTCUSD", 1, 2.93, 100.0, 98.0, 0.0, MAGIC + 2, 10**9)]
    rig.tick()
    assert len(rig.opened()) == 2 and rig.bot.tally["nitro"]["ends"] == {"taken": 2, mt5_module.ROOM: 1}
    # A size for a strong case that is the smaller one is not called the bigger one.
    rig.terminal.open_positions.clear()
    rig.bot.s.set("gold_lots_strong", 0.05)
    rig.tick()
    assert [o[3] for o in rig.opened()][-1] == 0.05 and "bigger size" not in took(rig)[-1]


def test_a_gold_size_of_the_owners_is_cut_to_the_room_or_left(rig):
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)
    rig.tick()
    # A trade that could lose 552 of the 600 that all open trades may lose together: 48 are left.
    rig.terminal.open_positions.append(Position(5, "BTCUSD", 1, 2.76, 100.0, 98.0, 0.0, MAGIC + 2, 10**9))
    rig.bot.s.set("gold_lots", 0.01)  # a size that fits is traded, however little room there is
    said = rig.bot.command("/sizes")
    assert "NITRO: stop-loss about 3.00 away. 0.01 lots, which lose 3.00 USD (0.0%) at the stop-loss\n" in said
    rig.bot.s.set("gold_lots", 0.2)  # cut to the room, as long as half of it is left
    said = rig.bot.command("/sizes")
    assert ("NITRO: stop-loss about 3.00 away. 0.16 lots, which lose 48.00 USD (0.5%) at the stop-loss (0.2 lots would "
            "risk 60.00 USD, and the limit for all open trades leaves 48.00, so it is 0.16)") in said
    assert "MODERATE: stop-loss about 5.00 away. no trade: the open trades use up the risk the account may carry" in said
    rig.bot.s.set("gold_lots", 0.4)
    assert "NITRO: stop-loss about 3.00 away. no trade: the open trades use up the risk" in rig.bot.command("/sizes")
    # What one trade may lose comes first: half of what is left of the size after that.
    rig.bot.s.set("gold_lots", 5.0)
    rig.bot.s.set("max_trade_risk", 0.009)  # 90: 0.3 lots for nitro, of which 0.16 fit
    assert "NITRO: stop-loss about 3.00 away. 0.16 lots, which lose 48.00 USD" in rig.bot.command("/sizes")
    rig.bot.s.set("max_trade_risk", 0.0102)  # 102: 0.34 lots, and 0.16 is less than half of that
    assert "NITRO: stop-loss about 3.00 away. no trade: the open trades use up the risk" in rig.bot.command("/sizes")
    # A signal is treated as /sizes says.
    rig.bot.s.set("max_trade_risk", 0.05)
    rig.bars = rig.terminal.bars = lambda s, tf, n: [[rig.candle, 100, 101, 99, 100.0]]
    for lots, opened in ((0.4, []), (0.2, [0.16])):
        rig.bot.s.set("gold_lots", lots)
        rig.plans = {"nitro": Setup(1, 3.0, 6.0)}
        rig.tick()
        assert [o[3] for o in rig.opened()] == opened
    assert rig.bot.tally["nitro"]["ends"] == {mt5_module.ROOM: 1, "taken": 1}


def test_an_account_without_money_is_no_fault(rig):
    rig.terminal.equity = 0.0
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    rig.tick()
    assert rig.opened() == [] and not any("HALTED" in s or "Daily loss" in s for s in rig.said)
    empty = [s for s in rig.said if "no money" in s]
    assert empty == ["There is no money in the account, so no trade can be opened. /status shows which account "
                     "MetaTrader is signed in to."]
    assert rig.bot.tally["nitro"]["ends"] == {mt5_module.EMPTY: 2} and rig.bot.store.get("halted") == ""
    why = rig.bot.command("/why")
    assert "there is no money in the account (2)" in why and "/status shows which account MetaTrader is signed in to." in why
    whole, rig.terminal.bars = rig.terminal.bars, lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)
    assert "NITRO: stop-loss about 3.00 away. no trade: there is no money in the account\n" in rig.bot.command("/sizes")
    on = rig.bot.command("/mode aggressive yes")  # what is said about it must not fail once it is set
    assert on.startswith("Aggressive gold is on.") and "SWING: stop-loss about 5.00 away. no trade: there is no money" in on
    rig.bot.command("/mode config")
    rig.terminal.bars = whole
    # Once money has come in, the limits count from there.
    rig.terminal.equity = 5_000.0
    rig.tick()
    assert len(rig.opened()) == 1 and rig.bot.store.number("peak") == 5_000.0
    assert rig.bot.store.number("day_start") == 5_000.0  # the day's loss as well: it began without money
    rig.terminal.equity = 5_400.0  # a good hour does not move where the day began
    rig.tick(new_candle=False)
    assert rig.bot.store.number("day_start") == 5_000.0
    rig.terminal.open_positions.clear()
    rig.terminal.equity = 4_851.0
    rig.tick()
    assert len(rig.opened()) == 2 and rig.bot.store.get("loss_day") == ""
    rig.terminal.open_positions.clear()
    rig.terminal.equity = 4_850.0  # 3% down since the money came
    rig.tick()
    assert "Daily loss limit reached (equity 4,850.00 USD). No new trades until 00:00 UTC." in rig.said[-1]
    assert len(rig.opened()) == 2 and rig.bot.store.number("day_start") == 5_000.0
    rig.terminal.equity = 0.0
    rig.tick(new_candle=False)
    assert any(s.startswith("HALTED: equity 0.00 is 100.0% below its peak.") for s in rig.said)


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
    market.finish(102.2, 102.0)  # 2.1 ahead, more than its first stop distance: a quarter of that is kept
    assert market.position.sl == 100.62 and rig.said[-1] == (
        f"NITRO moved the stop-loss of {GOLD} from 98.1 to 100.62, which keeps +52.00 USD of its profit. That is "
        "its entry price or better: this trade can lose no more than its costs.")
    market.finish(104.2, 104.0)
    assert market.position.sl == 101.12 and rig.said[-1] == (
        f"NITRO moved the stop-loss of {GOLD} from 100.62 to 101.12, which keeps +102.00 USD of its profit")
    assert "Arguing about each trade: on, trailing stops on every trade but swing's: on" in rig.bot.status()
    rig.bot.command("/off trail")  # the switch still ends it
    market.finish(108.0, 107.0)
    assert market.position.sl == 101.12
    # Switched on again, what the owner wishes for every trade goes on by what the price does from then on.
    rig.bot.command("/on trail")
    rig.terminal.price[GOLD] = (107.3, 107.4)
    rig.tick(new_candle=False)
    assert market.position.sl == 101.9  # a quarter of the 7.2 it is ahead now, not of the 7.9 it was
    market.finish(109.7, 107.3)  # the candle that was running then had begun before
    assert market.position.sl == 101.9
    market.finish(109.7, 107.3)
    assert market.position.sl == 102.5


@pytest.mark.parametrize("side, ahead", [(1, (101.7, 101.8)), (-1, (98.2, 98.3))])
def test_a_trade_whose_stop_loss_was_taken_away_gets_one_at_its_entry_price(rig, tmp_path, side, ahead):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BAD))
    rig.bot.s.set("trail_always", 1.0)
    market = Market(rig, side=side)
    entry = market.position.price
    rig.tick(new_candle=False)  # the bot has seen the trade with its stop-loss
    rig.terminal.open_positions[0] = dataclasses.replace(market.position, sl=0.0)  # as the owner can in MetaTrader
    sent = len(rig.terminal.sent)
    rig.tick(new_candle=False)
    assert market.position.sl == 0.0 and len(rig.terminal.sent) == sent  # not far enough ahead: nothing to do
    rig.terminal.price[GOLD] = ahead
    rig.tick(new_candle=False)
    assert market.position.sl == entry and rig.said[-1] == (
        f"NITRO moved the stop-loss of {GOLD} to {entry:g}. That is its entry price or better: this trade can lose "
        "no more than its costs.")


def test_a_short_without_a_stop_loss_is_followed_by_the_candles_too(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))
    market = Market(rig, side=-1)
    rig.tick(new_candle=False)  # the bot has seen the trade with its stop-loss
    rig.terminal.open_positions[0] = dataclasses.replace(market.position, sl=0.0)
    market.finish(100.5, 99.5, low=99.0)  # not three quarters of the stop distance ahead yet
    assert market.position.sl == 0.0
    market.finish(99.5, 96.0, low=95.0)
    assert market.position.sl == 98.75 and rig.said[-1].startswith(
        f"NITRO moved the stop-loss of {GOLD} to 98.75, which keeps +125.00 USD of its profit. That is")


def test_the_stop_goes_to_the_entry_price_without_waiting_for_the_candle(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BAD))
    rig.bot.s.set("trail_always", 1.0)
    market = Market(rig)
    assert ("\nThe stop-loss follows by itself: once the price reaches about 101.6 it moves to the entry price, and "
            "from about 102.1 on it keeps 25% of the best profit so far. In the backtest here a stop that stays did "
            "better: +40.0R against -40.0R. /settings") in took(rig)[0]
    rig.terminal.price[GOLD] = (101.5, 101.6)  # not quite three quarters of the stop distance ahead
    rig.tick(new_candle=False)
    assert market.position.sl == 98.1
    rig.terminal.price[GOLD] = (101.7, 101.8)
    rig.tick(new_candle=False)
    assert market.position.sl == 100.1 and rig.said[-1] == (
        f"NITRO moved the stop-loss of {GOLD} from 98.1 to 100.1. That is its entry price or better: this trade can "
        "lose no more than its costs.")
    rig.terminal.price[GOLD] = (105.0, 105.1)  # further ahead: a quarter of the 4.9 is kept, at once
    rig.tick(new_candle=False)
    assert market.position.sl == 101.32 and rig.said[-1] == (
        f"NITRO moved the stop-loss of {GOLD} from 100.1 to 101.32, which keeps +122.00 USD of its profit")
    sent = len(rig.terminal.sent)
    market.finish(105.5, 105.0)  # a little more: it moves on in steps of a tenth of the first stop distance
    assert len(rig.terminal.sent) == sent and market.position.sl == 101.32
    market.finish(106.0, 105.9)
    assert market.position.sl == 101.57 and rig.said[-1].startswith(
        f"NITRO moved the stop-loss of {GOLD} from 101.32 to 101.57, which keeps +147.00 USD")
    rig.terminal.price[GOLD] = (108.1, 108.2)  # beyond every candle that has finished
    rig.tick(new_candle=False)
    assert market.position.sl == 102.1
    # Where a candle has finished that far ahead, the stop goes where it belongs in one step.
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    market = Market(rig)
    said = len(rig.said)
    market.finish(103.5, 103.0)
    assert market.position.sl == 100.95 and [s for s in rig.said[said:] if "moved the stop-loss" in s] == [
        f"NITRO moved the stop-loss of {GOLD} from 98.1 to 100.95, which keeps +85.00 USD of its profit. That is its "
        "entry price or better: this trade can lose no more than its costs."]
    # Stopped at the entry price, the report says so.
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    market = Market(rig)
    ticket = market.position.ticket
    rig.terminal.price[GOLD] = (101.8, 101.9)
    rig.tick(new_candle=False)
    rig.terminal.outcomes[ticket] = (-0.3, "stop-loss")
    rig.terminal.open_positions.clear()
    rig.tick(new_candle=False)
    assert any(f"CLOSED nitro {GOLD} long: -0.30 USD (stop-loss at its entry price)" in s for s in rig.said)


def test_the_tighter_stop_keeps_a_share_of_the_profit_sooner(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BAD))
    rig.bot.s.set("trail_always", 1.0)
    rig.bot.s.set("size", 2.0)
    assert rig.bot.command("/set trail_tight on").startswith("Tighter trailing stop is now: on.")
    market = Market(rig)
    # What the backtest found about the usual rule is not said about this one, which it did not try.
    assert "BUY 2 " in took(rig)[0] and "did better" not in took(rig)[0] and (
        "\nThe stop-loss follows by itself: from about 100.9 on it keeps 25% of the best profit so far.\n"
    ) in took(rig)[0]
    assert "Arguing about each trade: on, tighter trailing stops on every trade but swing's: on" in rig.bot.status()
    rig.terminal.price[GOLD] = (100.8, 100.9)  # 0.7 ahead: not four tenths of the stop distance yet
    rig.tick(new_candle=False)
    assert market.position.sl == 98.1
    rig.terminal.price[GOLD] = (101.1, 101.2)
    rig.tick(new_candle=False)
    assert market.position.sl == 100.35 and rig.said[-1] == (
        f"NITRO moved the stop-loss of {GOLD} from 98.1 to 100.35, which keeps +50.00 USD of its profit. That is "
        "its entry price or better: this trade can lose no more than its costs.")
    rig.bot.command("/set trail_tight off")  # the stop stays where it is, and goes on as usual from there
    rig.terminal.price[GOLD] = (101.7, 101.8)
    rig.tick(new_candle=False)
    assert market.position.sl == 100.35
    rig.terminal.price[GOLD] = (102.5, 102.6)
    rig.tick(new_candle=False)
    assert market.position.sl == 100.7


def test_the_tighter_stop_moves_at_the_price_named_after_the_stop_went_to_the_entry_price_by_hand(rig, tmp_path):
    """There the stop moves in steps of a tenth of the first distance, which is just what the tighter
    stop keeps at the price it names: rounded to the symbol's prices, that is a step all the same."""
    rig.bot.s.set("trail_always", 1.0)
    rig.bot.s.set("trail_tight", 1.0)
    for stop, named, sl in ((2.31, 101.03, 100.33), (2.33, 101.04, 100.33), (2.37, 101.05, 100.34)):
        again(rig)
        market = Market(rig, stop=stop)
        assert f"follows by itself: from about {named} on it keeps" in took(rig)[-1]
        rig.terminal.price[GOLD] = (100.5, 100.6)
        assert "to the entry price 100.1." in rig.bot.command(f"/be {market.position.ticket}")
        rig.terminal.price[GOLD] = (round(named - 0.01, 2), named + 0.09)
        rig.tick(new_candle=False)
        assert market.position.sl == 100.1
        rig.terminal.price[GOLD] = (named, named + 0.1)
        rig.tick(new_candle=False)
        assert market.position.sl == sl
        # From there on a move has to be a tenth of the first distance: one that is short of it by more
        # than the rounding of a price is not made.
        short = round(100.1 + (sl - 100.1 + stop / 10 - 0.02) * 4, 2)
        rig.terminal.price[GOLD] = (short, short + 0.1)
        rig.tick(new_candle=False)
        assert market.position.sl == sl


def test_a_trade_sold_short_goes_to_its_entry_price_too_and_the_switch_stops_it(rig, tmp_path):
    rig.bot.s.set("trail_always", 1.0)
    market = Market(rig, side=-1)  # sold at 100, stop 102
    assert took(rig)[0].endswith("\nThe stop-loss follows by itself: once the price reaches about 98.5 it moves to "
                                 "the entry price, and from about 98 on it keeps 25% of the best profit so far.")
    rig.terminal.price[GOLD] = (98.3, 98.6)  # it is bought back at the higher of the two prices
    rig.tick(new_candle=False)
    assert market.position.sl == 102.0
    rig.terminal.price[GOLD] = (98.1, 98.4)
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
    assert len(took(rig)) == 2 and "follows by itself" not in took(rig)[-1]
    rig.terminal.price[GOLD] = (95.0, 95.1)
    rig.tick(new_candle=False)
    market.finish(100.5, 95.0, low=94.0)
    assert market.position.sl == 102.0


def test_only_the_owners_wish_moves_a_stop_between_candles(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))  # the backtest favours it, the owner has set nothing
    market = Market(rig)
    assert ("\nThe stop-loss follows by itself: once the price reaches about 101.6 it moves to the entry price, and "
            "from about 102.1 on it keeps 25% of the best profit so far, each time a candle finishes.\n") in took(rig)[0]
    rig.terminal.price[GOLD] = (103.0, 103.1)
    rig.tick(new_candle=False)
    assert market.position.sl == 98.1  # the backtest only knows finished candles
    market.finish(103.5, 103.0)
    assert market.position.sl == 100.95
    market.finish(103.6, 103.5)  # and by them it moves for the smallest step, as in the backtest
    assert market.position.sl == 100.97
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BAD))
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    Market(rig)
    assert "follows by itself" not in took(rig)[-1]
    # Where both the backtest and the owner are for it, nothing is said against it.
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))
    rig.bot.s.set("trail_always", 1.0)
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    rig.bot.store.clear("seen:")  # the same candle may give its signal again
    Market(rig)
    assert len(took(rig)) == 3 and "did better" not in took(rig)[-1]
    assert "on it keeps 25% of the best profit so far.\n" in took(rig)[-1]
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=GOOD))  # nor where it made no difference
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    rig.bot.store.clear("seen:")
    Market(rig)
    assert len(took(rig)) == 4 and "did better" not in took(rig)[-1]


def test_a_trade_that_ends_at_about_nothing_is_neither_a_loss_nor_a_win(rig, tmp_path):
    lost = "losses:nitro:" + GOLD
    rig.bot.s.set("size", 2.0)

    def trade(result, noted=True):
        """One more trade of two lots, which risks 400.00, ends with this result."""
        rig.terminal.open_positions.clear()
        rig.terminal.price[GOLD] = (100.0, 100.1)
        rig.bot.store.clear("seen:")
        ticket = Market(rig).position.ticket
        if not noted:
            rig.bot.store.set(notes="{}")
        rig.terminal.outcomes[ticket] = (result, "stop-loss")
        rig.terminal.open_positions.clear()
        rig.tick(new_candle=False)

    for _ in range(4):  # stopped at the entry price, each lost its costs
        trade(-0.6)
    assert rig.bot.store.number(lost) == 0 and not any("rests there" in s for s in rig.said)
    trade(-400.0)
    trade(-400.0)
    trade(-39.0)  # less than a tenth of what it risked
    trade(39.0)  # nor is a gain as small as that a win: the two losses before it still count
    assert rig.bot.store.number(lost) == 2
    trade(-41.0)
    assert any(s.startswith(f"NITRO lost 3 times in a row on {GOLD} and rests there for 24 hours") for s in rig.said)
    rig.bot.command("/on nitro")
    trade(-400.0)
    trade(41.0)
    assert rig.bot.store.number(lost) == 0
    trade(-400.0)
    trade(-0.6, noted=False)  # where the bot does not know what a trade risked, any loss is one
    assert rig.bot.store.number(lost) == 2


def test_a_stop_nearer_than_the_broker_allows_waits(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))
    market = Market(rig)
    market.finish(105.5, 101.5)  # the stop belongs at 101.45, five points under the price: the broker wants eleven
    assert market.position.sl == 98.1 and not any("moved the stop-loss" in s for s in rig.said)
    rig.terminal.price[GOLD] = (101.7, 101.8)
    rig.tick(new_candle=False)
    assert market.position.sl == 101.45


def test_the_prices_named_for_the_stop_are_the_first_at_which_it_moves(rig, tmp_path):
    rig.bot.s.set("trail_always", 1.0)

    def named(side, stop, even, since, short_of, there):
        """A trade with this stop distance names these two prices. Its stop moves at the first, and not before."""
        again(rig)
        market = Market(rig, side=side, stop=stop)
        assert (f"once the price reaches about {even} it moves to the entry price, and from about {since} on it "
                "keeps 25% of the best profit so far.") in took(rig)[-1]
        for price, sl in ((short_of, market.position.sl), (there, market.position.price)):
            rig.terminal.price[GOLD] = price
            rig.tick(new_candle=False)
            assert market.position.sl == sl

    # Bought at 100.1 or sold at 100. Three quarters of 2.5 are 1.875, which lies between two prices.
    named(1, 2.5, "101.98", "102.6", (101.97, 102.07), (101.98, 102.08))
    named(-1, 2.5, "98.12", "97.5", (98.03, 98.13), (98.02, 98.12))
    # The distance that counts is the one to the stop-loss as it was sent, a price like any other: 98.07 and 98.06.
    named(1, 2.027, "101.63", "102.13", (101.62, 101.72), (101.63, 101.73))
    named(1, 2.044, "101.63", "102.14", (101.62, 101.72), (101.63, 101.73))
    named(-1, 2.4, "98.2", "97.6", (98.11, 98.21), (98.1, 98.2))  # where the sums come out a hair off
    rig.bot.command("/set trail_tight on")
    again(rig)
    Market(rig, stop=2.3)  # four tenths of 2.3 are 0.92, a price as it is: no further than that
    assert "follows by itself: from about 101.02 on it keeps" in took(rig)[-1]


def test_a_price_above_a_hundred_thousand_is_named_to_the_cent(rig, tmp_path):
    """A number is shown with six digits unless more are asked for: the whole dollars of such a price."""
    assert [mt5_module.exact(n) for n in (104234.56, 100.10000000000001, 98.0, 0.5123)] == [
        "104234.56", "100.1", "98", "0.5123"]
    # Without its symbol a price is written out as well, however small or big: no power of ten.
    assert [mt5_module.exact(n) for n in (0.00001234, 12345678901.5, 0.0, 1e-7)] == [
        "0.00001234", "12345678900", "0", "0.0000001"]
    rig.bot.s.set("trail_always", 1.0)
    step = mt5test.SECONDS[styles.STYLES["nitro"].timeframe]
    rig.bars = rig.terminal.bars = lambda s, tf, n: [[999 * step, 104234.0, 104300.0, 104200.0, 104234.46]]
    rig.terminal.price[GOLD], rig.terminal.per_lot = (104234.46, 104234.56), 1.0
    rig.plans = {"nitro": Setup(1, 250.25, 500.5, "the candle is long")}
    rig.tick()
    rig.plans = {}
    # With its symbol, a price is shown to the symbol's digits: no rounding of a sum, and no power of ten.
    gold = rig.bot._symbol(GOLD)
    assert [mt5_module.exact(n, gold) for n in (104234.5679, 100.10000000000001, 98.0, 2000.0, 0.005)] == [
        "104234.57", "100.1", "98", "2000", "0.01"]
    small, whole = dataclasses.replace(gold, digits=8, point=1e-8), dataclasses.replace(gold, digits=0, point=1.0)
    assert mt5_module.exact(0.00002345, small) == "0.00002345" and mt5_module.exact(0.5, small) == "0.5"
    assert mt5_module.exact(43100.0, whole) == "43100" and mt5_module.exact(100.0, whole) == "100"
    assert "once the price reaches about 0.0000242 it moves to the entry price, and from about 0.00002445 on" in (
        rig.bot._following(styles.STYLES["nitro"], small, 1, 0.00002345, 0.00002245))
    fine = dataclasses.replace(gold, digits=5, point=1e-5)  # eleven digits: more than a price shows without its symbol
    assert "once the price reaches about 104309.56789 it moves to the entry price, and from about 104334.56789 on" in (
        rig.bot._following(styles.STYLES["nitro"], fine, 1, 104234.56789, 104134.56789))
    assert "XAUUSD.s at about 104234.56?\n" in rig.said[-1]
    assert "\nStop-loss 103984.31, target 104735.06, risk about" in rig.said[-1]
    rig.bot.command("/yes")
    assert "XAUUSD.s at about 104234.56\nStop-loss 103984.31, target 104735.06, risk about" in took(rig)[0]
    assert ("once the price reaches about 104422.25 it moves to the entry price, and from about 104484.81 on it "
            "keeps 25% of the best profit so far.") in took(rig)[0]
    ticket = rig.terminal.open_positions[0].ticket
    assert rig.bot.command(f"/be {ticket}") == (
        "nitro XAUUSD.s: not yet. The price (104234.46) has to be above the entry price 104234.56 first, by more "
        "than the broker's smallest distance for a stop.")
    rig.terminal.price[GOLD] = (104300.0, 104300.1)
    assert rig.bot.command(f"/be {ticket}") == (
        "nitro XAUUSD.s: stop-loss moved from 103984.31 to the entry price 104234.56. From here this trade can "
        "lose no more than its costs.")
    assert "from 104234.56, stop 104234.56" in rig.bot.status()
    filled = rig.terminal.open_positions[0]  # in two parts: the broker gives the price between them
    rig.terminal.open_positions[0] = dataclasses.replace(filled, price=104234.5679)
    assert "from 104234.57, stop 104234.56" in rig.bot.status()
    rig.terminal.open_positions[0] = filled
    assert rig.bot.command(f"/be {ticket}") == (
        "nitro XAUUSD.s: its stop-loss (104234.56) is at its entry price or better already.")
    rig.terminal.price[GOLD] = (104500.11, 104500.21)
    rig.tick(new_candle=False)
    assert rig.said[-1].startswith("NITRO moved the stop-loss of XAUUSD.s from 104234.56 to 104300.95, which keeps ")


def test_a_note_that_lacks_a_part_stops_no_round(rig, tmp_path):
    """No version of this program wrote such notes. A file that was damaged still stops no round."""
    rig.bot.s.set("trail_always", 1.0)
    market = Market(rig)
    for note in ({"trail": True}, {"before": 100.0}, {"trail": False, "first": 2.0, "before": 100.0, "rule": "fast",
                                                      "from": 0}):
        rig.bot.store.set(notes=json.dumps({str(market.position.ticket): note}))
        market.finish(101.0, 100.5)
        assert kept_about(rig, market)["first"] == 2.0 and market.position.sl == 98.1
    # A rule without the moment from which it counts: that moment is now, and what the price did before
    # moves no stop.
    rig.bot.store.set(notes=json.dumps({str(market.position.ticket): {"trail": False, "first": 2.0, "rule": "fast"}}))
    market.finish(104.0, 100.5)
    assert kept_about(rig, market)["from"] > 0 and market.position.sl == 98.1


def test_a_stop_just_short_of_the_entry_price_goes_there_without_waiting_for_a_step(rig, tmp_path):
    rig.bot.s.set("trail_always", 1.0)
    market = Market(rig)
    rig.tick(new_candle=False)
    rig.terminal.open_positions[0] = dataclasses.replace(market.position, sl=100.0)  # moved by hand, in MetaTrader
    rig.terminal.price[GOLD] = (101.7, 101.8)
    rig.tick(new_candle=False)
    assert market.position.sl == 100.1  # by less than a step, which only counts from the entry price on


def test_a_stop_is_not_sent_again_for_a_difference_no_broker_can_see(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))
    market = Market(rig)
    market.finish(105.5, 104.5)
    assert market.position.sl == 101.45
    sent = len(rig.terminal.sent)
    for reported in (101.45 + 1e-9, 101.45 - 1e-9):  # as a broker may report it
        rig.terminal.open_positions[0] = dataclasses.replace(market.position, sl=reported)
        rig.tick(new_candle=False)
        assert len(rig.terminal.sent) == sent


@pytest.mark.parametrize("trail, stop", [(BAD, 98.1), (BETTER, 100.62)])  # unless the backtest favours a trailing stop
def test_the_long_view_keeps_its_stop_where_it_is(rig, tmp_path, trail, stop):
    teach(rig, tmp_path, swing=lesson(GOOD, trail=trail))
    rig.bot.s.set("trail_always", 1.0)
    market = Market(rig, style="swing")
    assert ("keeps 25% of the best profit so far, each time a candle finishes." in took(rig)[-1]) == (trail is BETTER)
    rig.terminal.price[GOLD] = (103.0, 103.1)
    rig.tick(new_candle=False)
    assert market.position.sl == 98.1  # and never between candles
    market.finish(102.2, 102.0)
    assert market.position.magic == MAGIC + 5 and market.position.sl == stop


def kept_about(rig, market):
    return json.loads(rig.bot.store.get("notes"))[str(market.position.ticket)]


def test_a_trade_that_was_open_before_is_followed_by_what_the_price_does_from_then_on(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BAD))
    market = Market(rig)
    market.finish(101.0, 100.5)
    market.finish(110.0, 101.0)
    assert "rule" not in kept_about(rig, market)
    rig.bot.s.set("trail_always", 1.0)
    rig.tick(new_candle=False)  # it would be closed at once, had the stop followed all along
    assert market.position.sl == 98.1 and len(rig.terminal.open_positions) == 1
    assert (kept_about(rig, market)["rule"], kept_about(rig, market)["from"]) == ("fast", market.now - market.step)
    rig.terminal.price[GOLD] = (101.8, 101.9)  # ahead by three quarters of its first stop distance, seen now
    rig.tick(new_candle=False)
    assert market.position.sl == 100.1
    market.finish(110.0, 102.5)  # the candle that was running then: where it had been before does not count
    assert market.position.sl == 100.7  # a quarter of the 2.4 it is ahead now
    market.finish(103.5, 102.5)  # one that began since counts as a whole
    assert market.position.sl == 100.95
    rig.bot.s.set("trail_always", 0.0)  # and without the wish the stop stays where it is
    market.finish(108.0, 107.0)
    assert market.position.sl == 100.95 and kept_about(rig, market)["rule"] == ""
    rig.bot.s.set("trail_always", 1.0)  # until it comes back: from then on once more
    market.finish(109.0, 104.5)
    assert market.position.sl == 101.2 and kept_about(rig, market)["from"] == market.now - market.step


def test_a_trade_from_before_an_update_is_followed_from_then_on_too(rig, tmp_path):
    rig.bot.s.set("trail_always", 1.0)
    market = Market(rig)
    ticket = str(market.position.ticket)
    # As the version before kept it, which followed it by another rule.
    rig.bot.store.set(notes=json.dumps({ticket: {"bar": market.now, "before": 100.0, "first": 2.0, "trail": False,
                                                 "live": True}}))
    market.candles += [[market.now, 100, 110.0, 99, 101.0]]
    market.now += market.step
    rig.terminal.price[GOLD] = (101.0, 101.1)
    rig.tick(new_candle=False)
    assert market.position.sl == 98.1 and len(rig.terminal.open_positions) == 1
    assert (kept_about(rig, market)["rule"], kept_about(rig, market)["from"]) == ("fast", market.now - market.step)
    rig.terminal.price[GOLD] = (103.3, 103.4)
    rig.tick(new_candle=False)
    assert market.position.sl == 100.9
    # So is one that the backtest's rule followed there, candle by candle.
    rig.bot.s.set("trail_always", 0.0)
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    rig.bot.store.clear("seen:")
    market = Market(rig)
    ticket = str(market.position.ticket)
    rig.bot.store.set(notes=json.dumps({ticket: {"bar": market.now, "before": 100.0, "first": 2.0, "trail": True}}))
    market.candles += [[market.now, 100, 110.0, 99, 101.0]]
    market.now += market.step
    rig.terminal.price[GOLD] = (101.0, 101.1)
    rig.tick(new_candle=False)
    assert market.position.sl == 98.1 and len(rig.terminal.open_positions) == 1
    market.finish(111.0, 103.0)  # the candle that was running at the update
    assert market.position.sl == 98.1
    market.finish(103.5, 103.0)
    assert market.position.sl == 100.95
    # One whose stop was moved past its entry price by hand has no first distance to go by, and is left alone.
    rig.bot.s.set("trail_always", 1.0)
    rig.bot.store.set(notes="{}")
    rig.terminal.price[GOLD] = (109.0, 109.1)
    rig.tick(new_candle=False)
    assert market.position.sl == 100.95 and kept_about(rig, market)["first"] < 0 and "rule" not in kept_about(rig, market)


def test_a_trade_whose_order_was_not_seen_through_is_followed_from_then_on(rig, tmp_path):
    rig.bot.s.set("trail_always", 1.0)
    market = Market(rig)
    rig.bot.store.set(notes="{}")  # as if the order had got no clear answer
    rig.terminal.price[GOLD] = (101.8, 101.9)
    rig.tick(new_candle=False)
    assert market.position.sl == 100.1 and kept_about(rig, market)["from"] == market.position.time - market.step
    market.finish(105.0, 101.8)  # the candle that it began in, which was running then
    assert market.position.sl == 100.1
    market.finish(103.5, 101.8)
    assert market.position.sl == 100.95


def test_no_trade_is_closed_for_switching_the_tighter_stop_on(rig, tmp_path):
    rig.bot.s.set("trail_always", 1.0)
    market = Market(rig)
    market.finish(101.5, 100.3)  # 1.4 ahead and back: the tighter stop would stand at 100.45 by now
    assert market.position.sl == 98.1
    rig.bot.command("/set trail_tight on")
    rig.tick(new_candle=False)
    assert market.position.sl == 98.1 and len(rig.terminal.open_positions) == 1
    assert (kept_about(rig, market)["rule"], kept_about(rig, market)["from"]) == ("tight", market.now - market.step)
    rig.terminal.price[GOLD] = (101.3, 101.4)  # 1.2 ahead now
    rig.tick(new_candle=False)
    assert market.position.sl == 100.4
    # Nor where the stop follows candle by candle, as the backtest favours it.
    rig.bot.command("/set trail_tight off")
    rig.bot.s.set("trail_always", 0.0)
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    rig.bot.store.clear("seen:")
    market = Market(rig)
    market.finish(101.5, 100.3)
    assert market.position.sl == 98.1 and (kept_about(rig, market)["rule"], kept_about(rig, market)["from"]) == ("fast", 0)
    rig.bot.command("/set trail_tight on")
    market.finish(101.5, 100.3)
    market.finish(101.5, 100.3)  # the candle that was running then
    assert market.position.sl == 98.1 and len(rig.terminal.open_positions) == 1
    market.finish(101.3, 101.2)
    assert market.position.sl == 100.4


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
    # A trade whose stop-loss was taken away has none to move from.
    rig.terminal.open_positions[0] = dataclasses.replace(rig.terminal.open_positions[0], sl=0.0)
    assert rig.bot.command(f"/be {ticket}") == (f"nitro {GOLD}: stop-loss moved to the entry price 100. From here this "
                                                "trade can lose no more than its costs.")
    assert rig.terminal.open_positions[0].sl == 100.0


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
    assert (note["trail"], note["rule"], note["from"]) == (False, "fast", 0) and note["first"] == pytest.approx(2.0)
    rig.terminal.price[GOLD] = (102.3, 102.4)  # followed by the first distance, not by none
    rig.tick(new_candle=False)
    assert rig.terminal.open_positions[0].sl == 100.65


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


def test_the_long_views_record_counts_what_came_true():
    up, down = trend(400, 100, 0.5), trend(400, 300, -0.5)
    assert view_record(up) == {1: (179, 179), -1: (0, 0)} and view_record(down) == {1: (0, 0), -1: (179, 179)}
    # The first 200 candles say nothing yet, and the last 21 cannot be judged yet.
    assert (SETTLED, AHEAD) == (200, 21) and view_record(up[:221]) == view_record([]) == {1: (0, 0), -1: (0, 0)}
    assert view_record(up[:222]) == {1: (1, 1), -1: (0, 0)}
    # A rise that turns: the last calls before the top were wrong, the ones after it right.
    assert view_record([*up, *trend(60, 300, -1.5)]) == {1: (184, 215), -1: (11, 11)}
    assert view_record([*down, *trend(60, 100, 1.5)]) == {1: (11, 11), -1: (184, 215)}
    # A price that stands still has not gone further. It is the closing price that counts.
    still = [*up[:379], *[[0, 295.0, 296.0, 288.5, 289.5]] * 60]
    assert view_record(still) == {1: (178, 218), -1: (0, 0)}
    # Each day is judged by the candle 21 later: the newest one counts for the last day that can be judged.
    assert view_record([*up[:-1], [0, 299.5, 300.5, 99.0, 100.0]]) == {1: (178, 179), -1: (0, 0)}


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
    daily = {GOLD: trend(700, 100, 0.5), "BTCUSD": trend(700, 400, -0.5), "ETHUSD": trend(100, 100, 0.5)}
    whole = rig.terminal.bars

    def bars(symbol, timeframe, count):
        if timeframe != "1d":
            return whole(symbol, timeframe, count)
        if symbol == "SOLUSD":
            raise Mt5Error("not loaded")
        return daily.get(symbol, [])[-count:]

    rig.terminal.bars = bars
    rig.tick()  # swing has the candles it needs
    daily.update({GOLD: trend(400, 100, 0.5), "BTCUSD": trend(400, 300, -0.5)})  # fewer keep the sums below short
    said = rig.bot.command("/outlook")
    assert said.startswith("The big picture, from daily candles:\n")
    rose = f"{GOLD}: UP for at least 200 days. Price 300, 5 days +0.8%, 21 days +3.6%. Its past calls were right: UP on 100% of 179 days."
    fell = "BTCUSD: DOWN for at least 200 days. Price 100, 5 days -2.4%, 21 days -9.5%. Its past calls were right: DOWN on 100% of 179 days."
    assert f"{rose} SWING waits for its next signal there. In the backtest it made +40R in 200 trades there, 60 of them won.\n" in said
    assert f"{fell} SWING waits" in said
    assert "ETHUSD: too few daily candles to say (100)" in said and "SOLUSD: too few daily candles to say (0)" in said
    assert "not a forecast. A call was right when the price was further that way 21 daily candles later. " in said
    assert said.buttons[0] == [("News", "~news"), ("Lessons", "~lessons")]
    rig.terminal.open_positions.append(Position(9, GOLD, 1, 0.01, 290.0, 280.0, 0.0, MAGIC + 5, 10**9, 12.0))
    rig.bot.command("/off swing")
    said = rig.bot.command("/outlook")
    assert f"{rose} SWING holds it long, now +12.00 USD." in said
    assert f"{fell} SWING does not trade it: switched off." in said
    # A direction that began inside the candles at hand is dated, and the calls before the turn were wrong.
    daily[GOLD] = [*trend(400, 100, 0.5), *trend(40, 300, -1.5)]
    assert f"{GOLD}: DOWN for 12 days. Price 240, 5 days -3.0%, 21 days -11.6%. Its past calls were right: UP on 86% of 215 days. " in rig.bot.command("/outlook")
    daily[GOLD] = [*trend(400, 100, 0.5), *trend(20, 300, -1.5)]
    assert f"{GOLD}: no clear direction for 5 days. Price 270, " in rig.bot.command("/outlook")
    daily[GOLD] = [*trend(400, 100, 0.5), *trend(60, 300, -1.5)]
    assert "Its past calls were right: UP on 86% of 215 days, DOWN on 100% of 11 days. SWING" in rig.bot.command("/outlook")
    # How long a direction has lasted is only known as far back as the averages say anything.
    daily[GOLD] = [*trend(177, 100, 0.5), *trend(73, 188.5, -1.5)]
    assert f"{GOLD}: DOWN for 49 days. " in rig.bot.command("/outlook")
    daily[GOLD] = [*trend(176, 100, 0.5), *trend(74, 188, -1.5)]
    assert f"{GOLD}: DOWN for at least 50 days. " in rig.bot.command("/outlook")
    # Where no day pointed either way, nothing is said about past calls.
    daily[GOLD] = [[0, 100.0, 101.0, 99.0, 100.0]] * 250
    assert f"{GOLD}: no clear direction for at least 50 days. Price 100, 5 days +0.0%, 21 days +0.0%. SWING" in rig.bot.command("/outlook")
    daily[GOLD] = [[0, 104234.56, 104240.0, 104230.0, 104234.56]] * 250  # named to the cent, however big it is
    assert f"{GOLD}: no clear direction for at least 50 days. Price 104234.56, 5 days" in rig.bot.command("/outlook")
    daily[GOLD] = trend(249, 100, 0.5)
    assert f"{GOLD}: too few daily candles to say (249)" in rig.bot.command("/outlook")
    daily[GOLD] = trend(250, 100, 0.5)
    assert f"{GOLD}: UP for at least 50 days. Price 225, 5 days +1.1%, 21 days +4.9%. Its past calls were right: UP on 100% of 29 days. SWING" in rig.bot.command("/outlook")


def test_the_long_view_says_so_when_metatrader_has_too_few_daily_candles(rig, tmp_path):
    teach(rig, tmp_path, swing=lesson(GOOD))
    daily, whole = {GOLD: trend(599, 40, 0.1)}, rig.terminal.bars  # a slow rise to where the price is now
    rig.terminal.bars = lambda s, tf, n: daily[s][-n:] if tf == "1d" and s in daily else whole(s, tf, n)
    rig.plans = {"swing": Setup(1, 2.0, 0)}
    rig.tick()
    told = (f"SWING cannot trade {GOLD} yet: MetaTrader 5 has only 599 of the 600 1d candles it needs. Scroll that "
            "chart back in MetaTrader to load more.")
    assert rig.opened() == [] and [s for s in rig.said if "cannot trade" in s] == [told]
    assert f"SWING (1d candles): not on {GOLD} (MetaTrader has too few candles)" in rig.bot.status()
    assert f"Its past calls were right: UP on 100% of 378 days. SWING does not trade it: {mt5_module.SHORT}." in rig.bot.command("/outlook")
    why = rig.bot.command("/why")
    assert 'Too few candles: scroll that chart back in MetaTrader 5 to load more, or raise "Max. bars in chart"' in why
    rig.tick()
    assert sum("cannot trade" in s for s in rig.said) == 1  # said once, not every round
    daily[GOLD] = trend(600, 40, 0.1)  # the candle that was waiting still counts
    rig.tick(new_candle=False)
    assert [o[1] for o in rig.opened()] == [GOLD] and "SWING took a trade" in took(rig)[0]
    assert mt5_module.SHORT not in rig.bot.status() and "Too few candles" not in rig.bot.command("/why")


def test_too_few_candles_are_told_only_where_the_style_would_trade(rig, monkeypatch):
    monkeypatch.setattr(mt5_module, "enough", styles.enough)  # here one candle is one candle, and no history
    rig.bot.command("/off swing")
    rig.tick()

    def told():
        return [s for s in rig.said if "cannot trade" in s]

    # ema would trade gold, and says what it needs. swing is switched off, and so are the coins.
    assert told() == [f"EMA cannot trade {GOLD} yet: MetaTrader 5 has only 1 of the 2,500 1h candles it needs. Scroll "
                      "that chart back in MetaTrader to load more."]
    assert rig.bot.short == {(name, symbol) for name in ("ema", "swing") for symbol in (GOLD, "BTCUSD")}
    assert f"EMA (1h candles): not on {GOLD} (MetaTrader has too few candles)" in rig.bot.status()
    assert "SWING (1d candles): not looking: switched off" in rig.bot.status()
    assert "Too few candles: scroll that chart back" in rig.bot.command("/why")
    rig.bot.command("/off ema")
    assert "Too few candles" not in rig.bot.command("/why")  # nothing that would trade waits for candles now
    rig.telegram.sent_at.clear()  # as after six hours, when it would be said again
    rig.said.clear()
    rig.tick()
    assert told() == []
    rig.bot.command("/on ema swing")
    rig.bot.command("/pause")
    rig.tick()
    assert told() == []  # nor while the owner has paused the bot
    rig.bot.command("/resume")
    rig.tick()
    assert [s.split(" yet")[0] for s in told()] == [f"EMA cannot trade {GOLD}", f"SWING cannot trade {GOLD}"]
    assert "has only 1 of the 600 1d candles it needs" in told()[1]
    # Another broker calls gold by another name, and has the candles: the old name is not waited for.
    monkeypatch.setattr(mt5_module, "enough", lambda style, bars: True)
    rig.terminal.login, rig.terminal.server, rig.terminal.names = 8, "Other-Demo", ["XAUUSD", "BTCUSD"]
    rig.terminal.price = {name: (100.0, 100.1) for name in rig.terminal.names}
    rig.tick()
    assert rig.bot.short == set() and "too few candles" not in rig.bot.status()


def test_the_outlook_calls_a_record_all_or_none_only_where_it_is_so(rig, monkeypatch):
    daily, whole = {GOLD: trend(250, 100, 0.5)}, rig.terminal.bars
    rig.terminal.bars = lambda s, tf, n: daily[s][-n:] if tf == "1d" and s in daily else whole(s, tf, n)
    rig.tick()
    for record, said in (({1: (427, 429), -1: (1, 300)}, "UP on 99% of 429 days, DOWN on 1% of 300 days."),
                         ({1: (429, 429), -1: (0, 300)}, "UP on 100% of 429 days, DOWN on 0% of 300 days."),
                         ({1: (214, 429), -1: (0, 0)}, "UP on 50% of 429 days."),
                         ({1: (2, 3), -1: (299, 300)}, "UP on 67% of 3 days, DOWN on 99% of 300 days.")):
        monkeypatch.setattr(mt5_module, "view_record", lambda bars, record=record: record)
        assert f" Its past calls were right: {said}" in rig.bot.command("/outlook"), said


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
    # A time without its zone, or one that no calendar of this century holds, is left out.
    odd = [{"title": "x", "country": "USD", "impact": "High", "date": d} for d in (
        "2026-12-30T14:00:00", "9999-12-31T23:59:59-14:00", "0001-01-01T00:00:00+14:00", "1999-12-31T23:59:59+00:00",
        "2100-01-01T00:00:00+00:00", "2000-01-01T00:00:01+00:00", "2099-12-31T23:59:59+00:00")]
    assert [e.when() for e in news_module.read(json.dumps(odd))] == ["Sat 01 Jan 00:00", "Thu 31 Dec 23:59"]
    long = news_module.read(json.dumps([{"title": "t" * 200, "country": "c" * 200, "impact": "i" * 200,
                                         "date": "2026-12-30T14:00:00+00:00"}]))[0]
    assert (len(long.title), len(long.currency), len(long.impact)) == (80, 8, 16)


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
        pieces, encoding, read, closed = ["the p".encode(), "agé".encode()], None, 0, 0

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            for piece in self.pieces:
                Reply.read += len(piece)
                yield piece

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            Reply.closed += 1

    def get(url, **kwargs):
        asked.update(kwargs, url=url)
        return Reply()

    monkeypatch.setattr(news_module.requests, "get", get)
    assert news_module.get("https://example.com/feed", q="gold") == "the pagé" and Reply.closed == 1
    assert asked["timeout"] == news_module.TIMEOUT and asked["params"] == {"q": "gold"} and asked["url"] == "https://example.com/feed"
    assert asked["stream"] is True  # or the whole of it would be read before its size is looked at
    Reply.encoding = "latin-1"
    assert news_module.get("https://example.com/feed") == "the pagÃ©"
    # A page of exactly the limit is taken. Of a longer one, no more is read than shows that it is longer.
    Reply.pieces, Reply.read = [b"x" * 1000] * (news_module.LIMIT // 1000), 0
    assert len(news_module.get("https://example.com/feed")) == news_module.LIMIT
    Reply.pieces, Reply.read, Reply.closed = [b"x" * 1000] * 50_000, 0, 0
    with pytest.raises(ValueError, match="too big"):
        news_module.get("https://example.com/feed")
    assert Reply.read == news_module.LIMIT + 1000 and Reply.closed == 1


def test_a_site_that_never_finishes_does_not_hold_up_the_round(monkeypatch):
    monkeypatch.setattr(news_module, "slow", [])
    assert news_module.within(1, lambda a, b=0: a + b, 2, b=3) == 5
    with pytest.raises(KeyError):
        news_module.within(1, lambda: {}["x"])
    stop = threading.Event()
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="no answer in time"):
        news_module.within(0.05, stop.wait)
    assert time.monotonic() - started < 1 and len(news_module.slow) == 1 and news_module.slow[0].daemon
    with pytest.raises(TimeoutError, match="no answer in time"):
        news_module.within(0.05, stop.wait)
    # Two that hang are enough: nothing more is begun until one of them has ended.
    begun = []
    with pytest.raises(TimeoutError, match="earlier fetches have not ended"):
        news_module.within(0.05, begun.append, 1)
    assert begun == [] and len(news_module.slow) == 2
    stop.set()
    for thread in news_module.slow:
        thread.join(1)
    assert news_module.within(0.05, lambda: "again") == "again" and news_module.slow == []
    # The calendar and the headlines both go through it.
    waits = []
    monkeypatch.setattr(news_module, "within", lambda seconds, work, *a, **k: waits.append(seconds) or work(*a, **k))
    news = News(fetch=lambda url, **params: calendar((20, "CPI m/m", "USD", "High")) if url == news_module.CALENDAR else feed("One"))
    news.refresh()
    assert news.known and news.headlines("gold") == ["One"] and waits == [news_module.WHOLE] * 2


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


def test_news_further_away_or_of_another_kind_does_not_stop_a_trade(rig):
    rig.bot.news = News(fetch=lambda url, **params: calendar(
        (45, "CPI m/m", "USD", "High"), (5, "PMI", "USD", "Medium"), (5, "ECB Rate", "EUR", "High")))
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert len(rig.opened()) == 1
    rig.terminal.open_positions.clear()
    rig.bot.m = dataclasses.replace(rig.cfg.mt5, news_minutes=60)
    rig.tick()
    assert len(rig.opened()) == 1
    rig.bot.m = dataclasses.replace(rig.cfg.mt5, news_minutes=0)  # switched off in config.toml: not even fetched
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


def test_news_says_how_far_the_calendar_reaches(rig, monkeypatch):
    def utc(text):
        return datetime.fromisoformat(text + "+00:00").timestamp()

    clock = [utc("2026-12-24T12:00")]  # a Thursday
    monkeypatch.setattr(news_module.time, "time", lambda: clock[0])
    week = json.dumps([{"title": "GDP q/q", "country": "USD", "date": "2026-12-23T13:30:00+00:00", "impact": "High"},
                       {"title": "PCE m/m", "country": "USD", "date": "2026-12-25T13:30:00+00:00", "impact": "High"}])
    rig.bot.news = News(fetch=lambda url, **params: feed() if params else week)
    said = rig.bot.command("/news")
    assert said.startswith("News for the dollar in the next three days (UTC):\n  Fri 25 Dec 13:30 BIG: PCE m/m\nThe bot opens")
    assert rig.bot.news.covers(72) and rig.bot.news.covers(89.9) and not rig.bot.news.covers(90)  # to Monday 06:00
    fetched = rig.bot.news.at
    rig.bot.news.at = clock[0] - news_module.STALE  # one that is too old to rely on reaches nowhere
    assert not rig.bot.news.covers(1)
    rig.bot.news.at = fetched
    clock[0] = utc("2026-12-25T06:00")  # three days from now is next week, which the calendar does not hold
    said = rig.bot.command("/news")
    assert said.startswith("News for the dollar in what is left of this week (UTC):\n  Fri 25 Dec 13:30 BIG: PCE m/m\n"
                           "The calendar ends with this week. Next week's is read as soon as it is out.\nThe bot opens")
    clock[0] = utc("2026-12-26T12:00")
    assert rig.bot.command("/news").startswith(
        "No news that moves the dollar much is due in what is left of this week.\nThe calendar ends with this week. "
        "Next week's is read as soon as it is out.\nThe bot opens")
    clock[0] = utc("2026-12-28T06:00")  # and then it is last week's
    assert not rig.bot.news.covers(0) and rig.bot.command("/news").startswith("This week's calendar of economic news could not")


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
    rig.type("Pause")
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


def say(rig, text):
    """What the bot answers to a message typed in Telegram."""
    before = len(rig.said)
    rig.type(text)
    rig.tick(new_candle=False)
    return rig.said[before:]


def test_a_sentence_that_begins_with_a_command_word_is_not_a_command(rig):
    rig.bot.store.set(**{"off:crypto": ""})
    rig.tick()
    rig.terminal.open_positions += [Position(5, GOLD, 1, 0.1, 100.0, 95.0, 0.0, MAGIC + 2, 10**9),
                                    Position(6, "BTCUSD", 1, 0.1, 100.0, 95.0, 0.0, MAGIC + 4, 10**9)]
    rig.bot.store.set(halted=mt5_module.DRAWDOWN, peak="20000.0")
    menu = ["I only know the commands below. Press one, or send /help."]
    for text in ("Resume tomorrow morning", "Pause please", "Backtest results please", "On it", "Off to bed", "off",
                 "Yes please", "No trades today?", "yes 1 2", "Be careful", "be 5 6", "Set a reminder",
                 "set max_trade_risk 0.1 now", "set max_trade_risk 0.1 yes please", "mode aggressive now",
                 "mode quiet", "why did you not trade", "status report", "close?", "yes \u00b2", "be \u2460"):
        assert say(rig, text) == menu, text
    assert say(rig, "/yes \u00b2") == [mt5_module.HELP]  # no number, so no answer: with the stroke it gets the commands
    assert rig.bot.answer("\u00b2", True) == "There is no open question with that number. It may have lapsed."
    assert rig.bot.store.get("halted") == mt5_module.DRAWDOWN and rig.bot.store.get("peak") == "20000.0"
    assert rig.bot.s.changed() == {} and rig.bot.pending is None and not rig.bot.store.get("off:ask")
    # A trade is closed for words that name it, and for no others: with the stroke as without it.
    for text in ("close call on gold today", "Close the gold trade?", "/close the gold trade", "/close gold now",
                 "close everything", "/close 7", "close nitro soon"):
        said = say(rig, text)
        assert len(said) == 1 and said[0].startswith(f'No open trade fits "{text.lower().split(None, 1)[1]}".'), text
        assert said[0].buttons[0] == [("moderate XAUUSD.s +0.00 USD", "close 5")]
    assert len(rig.terminal.open_positions) == 2 and rig.terminal.sent == []
    # The exact words of a command do count without the stroke.
    assert say(rig, "off news")[0].startswith("Switched off: news") and rig.bot.off("news")
    assert say(rig, "On news ask")[0].startswith("Switched on: news, ask") and not rig.bot.off("news")
    assert say(rig, "set max_trade_risk")[0].startswith("Most one trade may lose: 5%")
    assert say(rig, "set")[0].startswith("Settings.") and say(rig, "mode")[0].startswith("Settings.")
    assert say(rig, "Set max_trade_risk 2%")[0].startswith("Most one trade may lose is now: 2%.")
    assert say(rig, "mode aggressive")[0].startswith("Aggressive gold would set:")
    assert say(rig, "mode aggressive yes")[0].startswith("Aggressive gold is on.")
    assert say(rig, "mode config yes")[0].startswith("All settings are as in config.toml again.")
    assert say(rig, "why new")[0].startswith("No candle has finished since the count began.")
    assert say(rig, "be 5")[0].startswith(f"moderate {GOLD}: not yet.")
    assert say(rig, "yes 4") == ["There is no open question with that number. It may have lapsed."]
    assert say(rig, "Resume") == ["New trades are on."] and rig.bot.store.get("halted") == ""
    assert say(rig, "close gold")[0] == f"moderate {GOLD}: closed" and [p.ticket for p in rig.terminal.open_positions] == [6]
    assert say(rig, "close ema btcusd")[0] == "ema BTCUSD: closed" and rig.terminal.open_positions == []


CLOSED = "My question about that setting is closed, so this changes nothing."
LAPSED = ("My question about that setting has lapsed after 10 minutes: nothing was changed. To change it, start "
          "again from /settings.")
TRADE = " For a trade, press the button under its question, or send /{} and its number."


def test_a_typed_yes_answers_what_the_bot_asked_back(rig, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(mt5_module.time, "monotonic", lambda: clock[0])
    rig.tick()
    asked = say(rig, "/set max_trade_risk 10%")[0]
    assert mt5_module.CONFIRM == 600  # ten minutes, as long as a question about a trade is open at least
    assert asked.endswith("Change it?") and rig.bot.pending == (
        1000.0 + mt5_module.CONFIRM, "/" + marked(rig, "set max_trade_risk 0.1 yes"))  # as its button has it
    assert say(rig, "yes")[0].startswith("Most one trade may lose is now: 10%.") and rig.bot.pending == mt5_module.OVER
    assert say(rig, "yes") == [CLOSED]  # the same word again answers nothing
    say(rig, "/set max_trade_risk 20%")
    assert say(rig, "No")[0].startswith("Nothing was changed.\nSettings.") and rig.bot.s.get("max_trade_risk") == 0.1
    assert rig.bot.pending == mt5_module.OVER  # answered: closed for the next word alone, not for ten minutes
    assert say(rig, "yes") == [CLOSED]
    # Only while nothing else has been said since, and not for ever.
    say(rig, "/set max_trade_risk 20%")
    say(rig, "/status")
    assert say(rig, "yes") == [CLOSED] and rig.bot.s.get("max_trade_risk") == 0.1
    say(rig, "/set max_trade_risk 20%")
    clock[0] += mt5_module.CONFIRM
    assert say(rig, "yes") == [LAPSED] and say(rig, "yes") == [CLOSED]
    assert rig.bot.s.get("max_trade_risk") == 0.1
    say(rig, "/set max_trade_risk 20%")
    clock[0] += mt5_module.CONFIRM - 1
    assert say(rig, "/yes")[0].startswith("Most one trade may lose is now: 20%.")
    # The other two questions of this kind are answered the same way.
    assert say(rig, "/mode aggressive")[0].startswith("Aggressive gold would set:")
    assert rig.bot.pending[1] == "/" + marked(rig, "mode aggressive yes")
    assert say(rig, "yes")[0].startswith("Aggressive gold is on.")
    say(rig, "/set max_open_risk 1%")
    assert say(rig, "/mode config")[0].startswith("As in config.toml would raise:")
    assert rig.bot.pending[1] == "/" + marked(rig, "mode config yes")
    assert say(rig, "yes")[0].startswith("All settings are as in config.toml again.") and rig.bot.s.changed() == {}


def test_a_typed_yes_never_takes_a_trade_that_was_not_meant(rig, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(mt5_module.time, "monotonic", lambda: clock[0])
    rig.plans = {"swing": Setup(1, 2.0, 0, "nearly")}
    rig.tick()
    rig.plans = {}
    assert list(rig.bot.questions) == [1]
    say(rig, "/set max_trade_risk 10%")
    which = ["Which one? For the setting, press the button under it. For a trade, press the button under its "
             "question, or send /yes and its number."]
    assert say(rig, "yes") == which and say(rig, "/yes") == which  # and it stays open for the next word
    assert rig.opened() == [] and rig.bot.s.get("max_trade_risk") == 0.05 and list(rig.bot.questions) == [1]
    assert say(rig, "no")[0].endswith("or send /no and its number.") and list(rig.bot.questions) == [1]
    press(rig, "~set max_trade_risk 0.1 yes")
    rig.tick(new_candle=False)
    assert rig.bot.s.get("max_trade_risk") == 0.1 and rig.opened() == []
    # A number always means the trade. And once that question has lapsed, the setting is what is left.
    say(rig, "/set max_trade_risk 20%")
    assert say(rig, "/no 1") == [f"Left it: swing {GOLD}."] and rig.bot.pending == (1000.0 + mt5_module.CONFIRM, "")
    rig.plans = {"swing": Setup(1, 2.0, 0, "nearly")}
    rig.tick()
    rig.plans = {}
    say(rig, "/set max_trade_risk 20%")
    clock[0] += mt5_module.CONFIRM - 1
    assert say(rig, "yes") == which
    rig.bot.questions = {n: (clock[0], *q[1:]) for n, q in rig.bot.questions.items()}  # lapsed this moment
    assert say(rig, "yes")[0].startswith("Most one trade may lose is now: 20%.") and rig.opened() == []


def test_a_yes_after_a_question_about_a_setting_is_never_for_a_trade(rig, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(mt5_module.time, "monotonic", lambda: clock[0])
    rig.plans = {"swing": Setup(1, 2.0, 0, "nearly")}
    rig.tick()
    rig.plans = {}
    assert list(rig.bot.questions) == [1]  # open for six hours
    # Too late for the setting: the word is not passed on to the trade, however often it is sent.
    say(rig, "/set max_trade_risk 10%")
    clock[0] += mt5_module.CONFIRM + 60
    assert say(rig, "yes") == [LAPSED + TRADE.format("yes")]
    assert say(rig, "Yes") == [CLOSED + TRADE.format("yes")] and say(rig, "no") == [CLOSED + TRADE.format("no")]
    assert rig.opened() == [] and list(rig.bot.questions) == [1] and rig.bot.s.get("max_trade_risk") == 0.05
    # The same after "Which one?" ...
    say(rig, "/set max_trade_risk 10%")
    assert say(rig, "yes")[0].startswith("Which one?")
    clock[0] += mt5_module.CONFIRM
    assert say(rig, "yes") == [LAPSED + TRADE.format("yes")] and say(rig, "/no") == [CLOSED + TRADE.format("no")]
    # ... after the button was pressed and the word typed on top of it ...
    say(rig, "/set max_trade_risk 10%")
    press(rig, "~set max_trade_risk 0.1 yes")
    said = say(rig, "yes")
    assert said[0].startswith("Most one trade may lose is now: 10%.") and said[1:] == [CLOSED + TRADE.format("yes")]
    say(rig, "/set max_trade_risk 20%")
    press(rig, "~settings")  # its No button
    said = say(rig, "no")
    assert said[0].startswith("Settings.") and said[1:] == [CLOSED + TRADE.format("no")]
    # ... and after anything that is not a command, which closes the question.
    for text in ("hmm, let me think", "No thanks", "No.", "/"):
        say(rig, "/set max_trade_risk 20%")
        answer = say(rig, text)
        assert answer == (["Nothing was changed. I only know the commands below. Press one, or send /help."]
                          if text != "/" else [mt5_module.HELP]), text
        assert say(rig, "yes") == [CLOSED + TRADE.format("yes")], text
    say(rig, "/set max_trade_risk 20%")
    rig.updates.append({"update_id": len(rig.updates) + 1, "message": {"chat": {"id": int(CHAT)}, "sticker": {}}})
    assert say(rig, "yes") == [CLOSED + TRADE.format("yes")]
    assert say(rig, "not now") == ["I only know the commands below. Press one, or send /help."]  # nothing was open
    say(rig, "/set max_trade_risk 20%")
    clock[0] += mt5_module.CONFIRM + 1  # an answer in words that comes too late is told the same
    assert say(rig, "no thanks")[0].startswith("Nothing was changed. I only know")
    assert say(rig, "no") == [CLOSED + TRADE.format("no")]
    assert rig.opened() == [] and list(rig.bot.questions) == [1] and rig.bot.s.get("max_trade_risk") == 0.1
    # Somebody else's words change none of this.
    say(rig, "/set max_trade_risk 20%")
    rig.type("hello", chat="99")
    assert say(rig, "no")[0].startswith("Which one?")
    # Other commands do not make a plain yes one for the trade while the question about the setting is
    # less than ten minutes old and has no answer: the owner may still mean it.
    asked_at = clock[0]
    say(rig, "/status")
    assert rig.bot.pending == (asked_at + mt5_module.CONFIRM, "")
    assert say(rig, "yes") == [CLOSED + TRADE.format("yes")] and say(rig, "/sizes") and say(rig, "/why")
    assert say(rig, "no") == [CLOSED + TRADE.format("no")]
    assert say(rig, "hello") == ["I only know the commands below. Press one, or send /help."]
    clock[0] += mt5_module.CONFIRM - 1
    say(rig, "/status")
    assert say(rig, "yes") == [CLOSED + TRADE.format("yes")]
    assert rig.opened() == [] and list(rig.bot.questions) == [1] and rig.bot.s.get("max_trade_risk") == 0.1
    # Once those ten minutes are over, a command ends it, and a plain yes is for the trade again:
    # also after a look at the settings or a sentence, where nothing was asked.
    clock[0] += 1
    say(rig, "/status")
    assert say(rig, "/settings")[0].startswith("Settings.") and rig.bot.pending is None
    assert say(rig, "hello") == ["I only know the commands below. Press one, or send /help."] and rig.bot.pending is None
    said = say(rig, "yes")
    assert said[-1] == f"Taking it: swing {GOLD}." and [o[1] for o in rig.opened()] == [GOLD]
    assert rig.bot.s.get("max_trade_risk") == 0.1


def test_an_answer_that_is_mistyped_with_the_stroke_closes_the_question_as_well(rig, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(mt5_module.time, "monotonic", lambda: clock[0])
    rig.plans = {"swing": Setup(1, 2.0, 0, "nearly")}
    rig.tick()
    rig.plans = {}
    unchanged = ["Nothing was changed.\n" + mt5_module.HELP]
    for text in ("/yes.", "/yess", "/ok", "/yes please", "/yes 1 2", "/no thanks", "/nein", "/on", "/yes \u00b2"):
        say(rig, "/set max_trade_risk 10%")
        assert say(rig, text) == unchanged, text
        word = "no" if text.startswith("/n") else "yes"
        assert say(rig, word) == [CLOSED + TRADE.format(word)], text
    # Too late for the setting, it is the same: no command, so nothing ends what was asked.
    say(rig, "/set max_trade_risk 10%")
    clock[0] += mt5_module.CONFIRM + 5
    assert say(rig, "/yes.") == unchanged and say(rig, "yes") == [CLOSED + TRADE.format("yes")]
    assert say(rig, "/yes.") == [mt5_module.HELP]  # nothing is waiting any more
    assert say(rig, "yes") == [CLOSED + TRADE.format("yes")]
    assert rig.opened() == [] and list(rig.bot.questions) == [1] and rig.bot.s.changed() == {}
    # The real command gets no such line, and where nothing was asked the word is for the trade.
    assert say(rig, "/help") == [mt5_module.HELP] and rig.bot.pending is None
    assert say(rig, "/yes please") == [mt5_module.HELP] and say(rig, "/ok") == [mt5_module.HELP]
    assert say(rig, "yes")[-1] == f"Taking it: swing {GOLD}."


def test_a_yes_to_a_question_about_a_setting_counts_on_its_account_only(rig, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(mt5_module.time, "monotonic", lambda: clock[0])
    rig.tick()
    asked = say(rig, "/mode aggressive")[0]
    here = rig.bot._tag()
    assert len(here) == 7 and here[0] == "@" and int(here[1:], 16) >= 0
    assert asked.buttons[0][0] == ("Yes, switch it on", "~" + marked(rig, "mode aggressive yes"))
    mark = asked.buttons[0][0][1].split()[-1]  # the account, what was asked, and the minute it was asked in
    assert mark.startswith(here) and len(mark) == 18 and int(mark[7:11], 16) >= 0 and int(mark[11:], 16) == MINUTE
    assert len(("~" + marked(rig, "set gold_lots_strong 0.123457 yes")).encode()) <= 64  # all a button can carry
    rig.terminal.login, rig.terminal.real = 8, True  # MetaTrader is signed in to a real account meanwhile
    rig.tick(new_candle=False)
    assert rig.bot._tag() != here and rig.bot.pending == (1000.0 + mt5_module.CONFIRM, "")
    assert say(rig, "yes") == [CLOSED] and rig.bot.s.changed() == {}
    press(rig, asked.buttons[0][0][1])
    rig.tick(new_candle=False)
    assert rig.said[-1].startswith("That button was under a question about another account, so nothing was changed.\n"
                                   "Settings.") and rig.bot.s.changed() == {}
    press(rig, f"~set max_trade_risk 0.1 yes {here}")
    rig.tick(new_candle=False)
    assert rig.said[-1].startswith("That button was under a question about another account")
    assert rig.bot.s.changed() == {}
    # Asked here, it counts here: by its button, and typed out in full as before.
    again = say(rig, "/mode aggressive")[0]
    assert "This is a REAL account." in again
    assert again.buttons[0][0][1] == "~" + marked(rig, "mode aggressive yes")
    press(rig, again.buttons[0][0][1])
    rig.tick(new_candle=False)
    assert rig.said[-1].startswith("Aggressive gold is on.") and rig.bot.s.get("gold_lots") == 0.1
    assert say(rig, "/mode config yes")[0].startswith("All settings are as in config.toml again.")
    assert say(rig, "/set max_trade_risk 0.1 yes")[0].startswith("Most one trade may lose is now: 10%.")
    # A word that begins like the mark is a value like any other, and no other command looks for one.
    assert say(rig, "/set max_trade_risk @x")[0].startswith("Most one trade may lose was not changed")
    assert say(rig, "/close @x") == say(rig, "/close yes @x") == ["The bot has no open trade."]


def test_a_yes_button_counts_for_the_question_as_it_was_asked(rig, monkeypatch):
    again = mt5_module.AGAIN
    assert again == "Something has changed since that question was asked, so here it is as it stands now.\n"

    def pressed(data):
        press(rig, data)
        rig.tick(new_candle=False)
        return rig.said[-1]

    rig.tick()
    # A question of the version before this one: its button named the account alone, and what that
    # version set as Aggressive gold had no size of every trade in it. It is asked as it stands now.
    asked = pressed(f"~mode aggressive yes {rig.bot._tag()}")
    assert asked.startswith(mt5_module.OLD + "Aggressive gold would set:\n") and rig.bot.s.changed() == {}
    assert "  Size of every trade: x3 (1.5% to 5% of the account on a trade)\n" in asked
    assert asked.buttons == [[("Yes, switch it on", "~" + marked(rig, "mode aggressive yes")), ("No", "~settings")]]
    # The same where what the bot would set has changed since the question was asked.
    data = asked.buttons[0][0][1]
    monkeypatch.setitem(AGGRESSIVE, "size", 5.0)
    anew = pressed(data)
    assert anew.startswith(again) and "  Size of every trade: x5 (2.5% to 5% of the account" in anew
    assert anew.buttons[0][0][1] != data and rig.bot.s.changed() == {}
    monkeypatch.setitem(AGGRESSIVE, "size", 3.0)
    head, mark = data.rsplit(" ", 1)
    for i in range(7, 11):  # every letter of the mark for what was asked counts
        other = mark[:i] + ("0" if mark[i] != "0" else "1") + mark[i + 1:]
        assert pressed(f"{head} {other}").startswith(again) and rig.bot.s.changed() == {}
    assert pressed(data).startswith("Aggressive gold is on.\n") and rig.bot.s.get("size") == 3.0
    # Pressed twice, it has been done: nothing is asked or changed a second time.
    assert pressed(data).startswith("Aggressive gold is on already.\n") and rig.bot.pending == mt5_module.OVER
    shown = say(rig, "/mode aggressive")[0]
    assert shown == f"Aggressive gold is on already.\n{rig.bot.sizes()}" and shown.buttons == rig.bot.panel().buttons
    say(rig, "/mode config yes")
    # One setting. Its question said what the change comes to with the other settings as they were.
    asked = say(rig, "/set size 2")[0]
    assert asked.startswith("Size of every trade: from x1 to x2 (1% to 4% of the account on a trade).\n")
    say(rig, "/set max_trade_risk 2%")
    anew = pressed(asked.buttons[0][0][1])
    assert anew.startswith(again + "Size of every trade: from x1 to x2 (1% to 2% of the account on a trade).\n")
    assert anew.buttons[0][0][1] == "~" + marked(rig, "set size 2 yes") and rig.bot.s.get("size") == 1.0
    assert say(rig, "yes")[0].startswith("Size of every trade is now: x2.")  # a typed yes is for the new question
    assert pressed(anew.buttons[0][0][1]).startswith("Size of every trade is now: x2.")  # done already
    # A yes that is out of date is not needed where the change can lose no more than the settings do now.
    asked = say(rig, "/set max_trade_risk 10%")[0]
    assert asked.startswith("Most one trade may lose: from 2% to 10% (1,000.00 USD now).")
    say(rig, "/set max_trade_risk 15% yes")
    assert pressed(asked.buttons[0][0][1]).startswith("Most one trade may lose is now: 10%.")
    assert rig.bot.pending == mt5_module.OVER
    # Back to config.toml: its question showed what that would raise. After another change it is asked anew.
    say(rig, "/mode config yes")
    say(rig, "/set max_trade_risk 2%")
    asked = say(rig, "/mode config")[0]
    assert asked == ("As in config.toml would raise:\n  Most one trade may lose: from 2% to 5% (500.00 USD now)\n"
                     "That can lose more money than now. Change it?")
    say(rig, "/set max_open_risk 3%")  # going back would raise this as well by now, which nobody was asked about
    anew = pressed(asked.buttons[0][0][1])
    assert anew.startswith(again + "As in config.toml would raise:\n") and len(rig.bot.s.changed()) == 2
    assert "  Most all open trades may lose: from 3% to 6% (600.00 USD now)\n" in anew
    assert pressed(anew.buttons[0][0][1]).startswith("All settings are as in config.toml again.")
    assert rig.bot.s.changed() == {}
    assert pressed(anew.buttons[0][0][1]).startswith("Settings. Press one to change it.")  # pressed once more


def test_a_yes_that_is_out_of_date_raises_nothing_that_its_question_did_not_show(rig, tmp_path):
    again = mt5_module.AGAIN

    def pressed(data):
        press(rig, data)
        rig.tick(new_candle=False)
        return rig.said[-1]

    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)
    rig.tick()
    # Back to config.toml, asked while the size chosen for gold was bigger than a share of the account
    # gives: gold was not among what would rise. With a smaller size chosen since, it is.
    say(rig, "/set gold_lots 0.7 yes")
    say(rig, "/set daily_loss_limit 1%")
    asked = say(rig, "/mode config")[0]
    assert asked == ("As in config.toml would raise:\n  Stop for the day after losing: from 1% to 3% (300.00 USD now)\n"
                     "That can lose more money than now. Change it?")
    assert say(rig, "/set gold_lots 0.01")[0].startswith("Gold lots is now: 0.01.")
    anew = pressed(asked.buttons[0][0][1])
    assert anew == (again + "As in config.toml would raise:\n  Gold lots: from 0.01 to sized by risk (up to 0.66 "
                    "lots today)\n  Stop for the day after losing: from 1% to 3% (300.00 USD now)\n"
                    "That can lose more money than now. Change it?")
    assert rig.bot.s.changed() == {"gold_lots": 0.01, "daily_loss_limit": 0.01}
    assert anew.buttons[0][0][1] not in (asked.buttons[0][0][1], "~mode config yes")
    # Gold back to a share of the account, asked before every trade was made five times as big.
    say(rig, "/mode config yes")
    say(rig, "/set gold_lots 0.01 yes")
    asked = say(rig, "/set gold_lots 0")[0]
    assert asked.startswith("Gold lots: from 0.01 to sized by risk (up to 0.66 lots today).\n")
    say(rig, "/set size 5 yes")
    assert pressed(asked.buttons[0][0][1]) == (
        again + "Gold lots: from 0.01 to sized by risk (up to 1.66 lots today).\nThat can lose more money than now. "
        "Change it?")
    assert rig.bot.s.changed() == {"gold_lots": 0.01, "size": 5.0}
    # Aggressive gold, asked while the sizes for gold counted only for the styles that made money.
    say(rig, "/mode config yes")
    teach(rig, tmp_path, **{name: lesson(BAD) for name in styles.STYLES})
    asked = say(rig, "/mode aggressive")[0]
    assert "\nThe sizes for gold count in full for the styles that made money on gold in the backtest" in asked
    say(rig, "/off judge")
    anew = pressed(asked.buttons[0][0][1])
    assert anew.startswith(again + "Aggressive gold would set:\n") and rig.bot.s.changed() == {}
    assert "\nThe argument about each trade is switched off (/off judge), so the sizes for gold count in full" in anew
    say(rig, "/on judge")  # as it was asked again: the question holds, and so does its button
    assert pressed(asked.buttons[0][0][1]).startswith("Aggressive gold is on.\n")
    # The same when the bot has lost its backtest, or found one, since the question.
    say(rig, "/mode config yes")
    asked = say(rig, "/mode aggressive")[0]
    rig.bot.study = None
    anew = pressed(asked.buttons[0][0][1])
    assert anew.startswith(again) and "\nNo backtest is kept here, so the sizes for gold count in full" in anew
    assert rig.bot.s.changed() == {}
    # And when config.toml says something else by now: going back to it is another change than the one asked about.
    say(rig, "/set max_trade_risk 2%")
    asked = say(rig, "/mode config")[0]
    assert "  Most one trade may lose: from 2% to 5% (500.00 USD now)\n" in asked
    rig.bot.m = dataclasses.replace(rig.bot.m, max_trade_risk=0.1)
    anew = pressed(asked.buttons[0][0][1])
    assert anew.startswith(again) and "  Most one trade may lose: from 2% to 10% (1,000.00 USD now)\n" in anew
    assert rig.bot.s.get("max_trade_risk") == 0.02


def test_a_yes_button_counts_for_ten_minutes(rig, monkeypatch):
    """The numbers under a question are those of the moment it was asked in: what the account is
    worth, how far gold's stop-loss is away. Later it is asked again, as a question about a trade is."""
    def pressed(data):
        press(rig, data)
        rig.tick(new_candle=False)
        return rig.said[-1]

    old = mt5_module.OLD
    assert old == "That question was asked more than 10 minutes ago, so here it is as it stands now.\n"
    rig.tick()
    asked = say(rig, "/set max_trade_risk 10%")[0]
    monkeypatch.setattr(mt5_module, "minute", lambda: MINUTE + 10)
    assert pressed(asked.buttons[0][0][1]).startswith("Most one trade may lose is now: 10%.")
    say(rig, "/mode config yes")
    asked = say(rig, "/set max_trade_risk 10%")[0]
    monkeypatch.setattr(mt5_module, "minute", lambda: MINUTE + 21)
    anew = pressed(asked.buttons[0][0][1])
    assert anew == old + "Most one trade may lose: from 5% to 10% (1,000.00 USD now).\nThat can lose more money than now. Change it?"
    assert rig.bot.s.changed() == {} and anew.buttons[0][0][1] == "~" + marked(rig, "set max_trade_risk 0.1 yes")
    assert anew.buttons[0][0][1] != asked.buttons[0][0][1]
    assert say(rig, "yes")[0].startswith("Most one trade may lose is now: 10%.")  # the new question takes a typed yes
    say(rig, "/mode config yes")
    # A date that lies ahead, as after the PC's clock was set back, one that is no number, and none at all.
    data = anew.buttons[0][0][1]
    monkeypatch.setattr(mt5_module, "minute", lambda: MINUTE)
    for other in (data, data[:-7] + "zz", data[:-7], data + "0"):
        assert pressed(other).startswith(old + "Most one trade may lose: from 5% to 10%") and rig.bot.s.changed() == {}
    monkeypatch.setattr(mt5_module, "minute", lambda: MINUTE + 11)  # within ten minutes either way
    assert pressed(data).startswith("Most one trade may lose is now: 10%.")
    # What needs no yes any more is done, however old the button.
    say(rig, "/set max_trade_risk 20% yes")
    monkeypatch.setattr(mt5_module, "minute", lambda: MINUTE + 5000)
    assert pressed(data).startswith("Most one trade may lose is now: 10%.") and rig.bot.pending == mt5_module.OVER


def test_the_minute_on_a_question_is_the_clock_s(monkeypatch):
    monkeypatch.undo()  # the clock as it is, and no minute of these tests
    assert abs(mt5_module.minute() - time.time() / 60) <= 1 and isinstance(mt5_module.minute(), int)


def test_a_yes_counts_for_what_the_change_raises_as_the_account_and_config_stand(rig):
    """Whether going back to a size by risk makes a gold trade bigger depends on what the account
    is worth and on what config.toml gives each style. A yes, pressed or typed, is for the settings
    that its question listed: where the change would raise another by now, it is asked again."""
    again = mt5_module.AGAIN

    def pressed(data):
        press(rig, data)
        rig.tick(new_candle=False)
        return rig.said[-1]

    def start():
        say(rig, "/mode config yes")
        say(rig, "/set gold_lots 0.7 yes")
        say(rig, "/set daily_loss_limit 1%")
        asked = say(rig, "/mode config")[0]
        assert asked == ("As in config.toml would raise:\n  Stop for the day after losing: from 1% to 3% (300.00 USD "
                         "now)\nThat can lose more money than now. Change it?")
        return asked

    listed = (again + "As in config.toml would raise:\n  Gold lots: from 0.70 to sized by risk (up to {} lots today)\n"
              "  Stop for the day after losing: from 1% to 3% ({} USD now)\nThat can lose more money than now. Change it?")
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)
    rig.tick()
    asked = start()  # 0.7 lots are more than the 0.66 that a share of 10,000 gives: gold would not rise
    rig.terminal.equity = 20_000.0
    rig.tick(new_candle=False)
    assert pressed(asked.buttons[0][0][1]) == listed.format("1.33", "600.00")
    assert rig.bot.s.changed() == {"gold_lots": 0.7, "daily_loss_limit": 0.01}
    rig.terminal.equity = 10_000.0  # as it was asked, it is still answered by its button
    rig.tick(new_candle=False)
    assert pressed(asked.buttons[0][0][1]).startswith("All settings are as in config.toml again.")
    # A typed yes is a press of the button, and no more.
    start()
    rig.terminal.equity = 20_000.0
    rig.tick(new_candle=False)
    assert say(rig, "yes") == [listed.format("1.33", "600.00")] and len(rig.bot.s.changed()) == 2
    assert say(rig, "yes")[0].startswith("All settings are as in config.toml again.")  # to the question as it is now
    assert say(rig, "yes") == [CLOSED]
    # A question about one setting lists that setting, whatever going back to config.toml would raise by now.
    say(rig, "/set gold_lots 0.7 yes")
    asked = say(rig, "/set size 5")[0]
    rig.terminal.equity = 10_000.0
    rig.tick(new_candle=False)
    assert pressed(asked.buttons[0][0][1]).startswith("Size of every trade is now: x5.")
    # What config.toml gives a style, changed and the bot started again since the question.
    asked = start()
    whole = rig.bot.m
    rig.bot.m = dataclasses.replace(whole, risk_nitro=0.05)
    assert pressed(asked.buttons[0][0][1]) == listed.format("1.66", "300.00")
    rig.bot.m = whole
    # Anything else in config.toml counts as well, whether or not the question shows it.
    say(rig, "/mode config yes")
    for change in ({"m": dataclasses.replace(whole, risk_swing=0.011)},
                   {"cfg": dataclasses.replace(rig.bot.cfg, risk=dataclasses.replace(rig.bot.cfg.risk, max_drawdown=0.2))}):
        asked, before = say(rig, "/set size 5")[0], (rig.bot.m, rig.bot.cfg)
        for name, value in change.items():
            setattr(rig.bot, name, value)
        assert pressed(asked.buttons[0][0][1]).startswith(again + "Size of every trade: from x1 to x5")
        rig.bot.m, rig.bot.cfg = before
        assert pressed(asked.buttons[0][0][1]).startswith("Size of every trade is now: x5.")
        say(rig, "/mode config yes")


def test_a_yes_after_a_reply_that_asked_nothing_about_a_setting_is_for_no_trade(rig):
    """Aggressive gold that is on already asks nothing, and a button of another account is
    refused: the owner who sends yes on top of either meant the setting, and gets no trade."""
    rig.plans = {"swing": Setup(1, 2.0, 0, "nearly")}
    rig.tick()
    rig.plans = {}
    assert list(rig.bot.questions) == [1]
    say(rig, "/mode aggressive yes")
    assert say(rig, "/mode aggressive")[0].startswith("Aggressive gold is on already.") and rig.bot.pending == mt5_module.OVER
    assert say(rig, "yes") == [CLOSED + TRADE.format("yes")] and rig.opened() == []
    say(rig, "/status")
    press(rig, "~mode aggressive yes @000000abcd1c9c380")
    rig.tick(new_candle=False)
    assert rig.said[-1].startswith("That button was under a question about another account")
    assert rig.bot.pending == mt5_module.OVER
    assert say(rig, "yes") == [CLOSED + TRADE.format("yes")] and rig.opened() == [] and list(rig.bot.questions) == [1]
    assert say(rig, "/yes 1")[-1] == f"Taking it: swing {GOLD}."  # the trade is still answered by its number


def test_a_yes_on_top_of_the_button_for_several_settings_is_for_no_trade_either(rig):
    rig.plans = {"swing": Setup(1, 2.0, 0, "nearly")}
    rig.tick()
    rig.plans = {}
    say(rig, "/mode aggressive")
    press(rig, "~mode aggressive yes")
    said = say(rig, "yes")
    assert said[0].startswith("Aggressive gold is on.") and said[1:] == [CLOSED + TRADE.format("yes")]
    say(rig, "/set max_open_risk 1%")
    say(rig, "/mode config")
    press(rig, "~mode config yes")
    said = say(rig, "yes")
    assert said[0].startswith("All settings are as in config.toml again.") and said[1:] == [CLOSED + TRADE.format("yes")]
    assert rig.opened() == [] and list(rig.bot.questions) == [1]
    # The same where the bot knows of no question any more, as after a restart: the button still
    # carries the change, and a yes typed on top of it is for nothing.
    for command, done in (("set max_trade_risk 0.2 yes", "Most one trade may lose is now: 20%."),
                          ("mode aggressive yes", "Aggressive gold is on."),
                          ("mode config yes", "All settings are as in config.toml again.")):
        rig.bot.pending = None
        press(rig, "~" + (command if "config" in command else marked(rig, command)))
        said = say(rig, "yes")
        assert said[0].startswith(done) and said[1:] == [CLOSED + TRADE.format("yes")]
    assert rig.opened() == [] and list(rig.bot.questions) == [1]
    # The No button closes the question. A look at the settings after that is a command like any other.
    say(rig, "/set max_trade_risk 20%")
    press(rig, "~settings")
    press(rig, "~settings")
    assert say(rig, "no")[-1] == f"Left it: swing {GOLD}." and rig.bot.s.changed() == {}


def test_all_beside_a_place_closes_that_place_and_no_more(rig):
    rig.bot.store.set(**{"off:crypto": ""})
    rig.tick()

    def three():
        rig.terminal.open_positions[:] = [Position(5, GOLD, 1, 0.1, 100.0, 95.0, 0.0, MAGIC + 2, 10**9),
                                          Position(6, "BTCUSD", 1, 0.1, 100.0, 95.0, 0.0, MAGIC + 4, 10**9),
                                          Position(7, "ETHUSD", 1, 0.1, 100.0, 95.0, 0.0, MAGIC + 1, 10**9)]

    for text, left in (("close all gold", [6, 7]), ("/close all crypto", [5]), ("close all btcusd", [5, 7]),
                       ("close all 5", [6, 7]), ("Close all nitro", [5, 6]), ("close all nitro gold", [5, 6, 7]),
                       ("close all the gold trades", [5, 6, 7]), ("close all please", [5, 6, 7]),
                       ("close gold all", [6, 7]), ("close all", []), ("/close ALL", [])):
        three()
        said = rig.bot.command(text if text.startswith("/") else "/" + text)
        assert [p.ticket for p in rig.terminal.open_positions] == left, text
        assert said.startswith("No open trade fits") == (left == [5, 6, 7]), text


def test_going_back_to_config_asks_before_it_raises_a_limit(rig):
    rig.tick()
    for text in ("/set max_trade_risk 0.5%", "/set max_drawdown 5%", "/set max_open_risk 10% yes", "/set trail_always on"):
        rig.bot.command(text)
    asked = rig.bot.command("/mode config")
    assert asked == ("As in config.toml would raise:\n  Most one trade may lose: from 0.5% to 5% (500.00 USD now)\n"
                     "  Stop altogether after falling: from 5% to 15% (1,500.00 USD now)\n"
                     "That can lose more money than now. Change it?")
    assert asked.buttons == [[("Yes, change them", "~" + marked(rig, "mode config yes")), ("No", "~settings")]]
    assert rig.bot.command("/mode config no") == asked and len(rig.bot.s.changed()) == 4
    assert rig.bot.command("/mode config yes").startswith("All settings are as in config.toml again.")
    assert rig.bot.s.changed() == {}
    # What only goes down needs no yes.
    for text in ("/set max_open_risk 10% yes", "/set max_drawdown 30% yes", "/set daily_loss_limit 10% yes"):
        rig.bot.command(text)
    assert rig.bot.command("/mode config").startswith("All settings are as in config.toml again.")


def test_going_back_to_gold_sized_by_risk_asks_when_that_is_a_bigger_trade(rig):
    rig.bot.s.set("gold_lots", 0.01)  # before MetaTrader has told which account this is, nothing can be worked out
    assert rig.bot.command("/set gold_lots 0").endswith("Change it?")
    rig.bot.s.set("gold_lots", 0.0)
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)
    rig.tick()
    # By risk, nitro would trade 0.66 lots on this account: 200 of it, with a stop-loss 3.00 away.
    assert rig.bot.command("/set gold_lots").startswith("Gold lots: sized by risk (up to 0.66 lots today)\n")
    assert rig.bot.command("/set gold_lots 0").startswith("Gold lots is now: sized by risk.")  # as it is: no question
    rig.bot.command("/set gold_lots 0.01 yes")
    assert rig.bot.command("/set gold_lots").startswith("Gold lots: 0.01\n")
    asked = rig.bot.command("/set gold_lots 0")
    assert asked == ("Gold lots: from 0.01 to sized by risk (up to 0.66 lots today).\n"
                     "That can lose more money than now. Change it?")
    assert asked.buttons == [[("Yes, change it", "~" + marked(rig, "set gold_lots 0 yes")), ("No", "~settings")]]
    assert rig.bot.s.get("gold_lots") == 0.01
    rig.bot.command("/set gold_lots 0.66 yes")  # as big as that already
    assert rig.bot.command("/set gold_lots 0").startswith("Gold lots is now: sized by risk.")
    rig.bot.command("/set gold_lots 0.65 yes")
    assert rig.bot.command("/set gold_lots 0").endswith("Change it?")
    asked = rig.bot.command("/mode config")
    assert asked == ("As in config.toml would raise:\n  Gold lots: from 0.65 to sized by risk (up to 0.66 lots today)\n"
                     "That can lose more money than now. Change it?")
    rig.terminal.equity = 5_000.0  # half the account, half the size by risk
    rig.tick(new_candle=False)
    assert rig.bot.command("/mode config").startswith("All settings are as in config.toml again.")
    # Where it cannot be worked out, it asks: here MetaTrader has no candles to measure a stop-loss with.
    rig.bot.command("/set gold_lots 5 yes")
    rig.terminal.bars = lambda s, tf, n: [[rig.candle, 100, 101, 99, 100.0]]
    asked = rig.bot.command("/set gold_lots 0")
    assert asked == "Gold lots: from 5.00 to sized by risk.\nThat can lose more money than now. Change it?"
    rig.terminal.tick = lambda symbol: (_ for _ in ()).throw(Mt5Error("No price"))  # or MetaTrader has no price
    assert rig.bot.command("/set gold_lots 0").endswith("Change it?") and rig.bot.s.get("gold_lots") == 5
    assert rig.bot.command("/set gold_lots 0 yes").startswith("Gold lots is now: sized by risk.")


def test_going_back_to_config_counts_gold_with_the_limits_that_will_hold(rig):
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)
    rig.tick()
    rig.bot.command("/set gold_lots 0.2 yes")
    rig.bot.command("/set max_trade_risk 0.5%")  # one trade may lose 50: nitro's 0.2 lots are cut to 0.16
    assert "NITRO: stop-loss about 3.00 away. 0.16 lots, which lose 48.00 USD" in rig.bot.command("/sizes")
    asked = rig.bot.command("/mode config")
    assert asked == ("As in config.toml would raise:\n  Gold lots: from 0.20 to sized by risk (up to 0.66 lots today)\n"
                     "  Most one trade may lose: from 0.5% to 5% (500.00 USD now)\n"
                     "That can lose more money than now. Change it?")
    # A size that is the bigger one as it is asked for, and the smaller one as that limit cuts it now.
    rig.bot.command("/set gold_lots 0.7 yes")
    assert rig.bot.command("/mode config").startswith(
        "As in config.toml would raise:\n  Gold lots: from 0.70 to sized by risk (up to 0.66 lots today)\n  Most one")
    assert rig.bot.s.supposed == {} and rig.bot.s.get("max_trade_risk") == 0.005  # nothing was kept of it
    rig.bot.command("/mode config yes")
    assert "NITRO: stop-loss about 3.00 away. 0.66 lots, which lose 198.00 USD" in rig.bot.command("/sizes")


def test_a_strong_size_is_compared_as_what_it_comes_to(rig):
    rig.terminal.bars = lambda s, tf, n: FakeTerminal.bars(rig.terminal, s, tf, n)
    rig.terminal.equity = 5_000.0  # sized by risk, a gold trade is then 0.33 lots at most: less than is set below
    rig.tick()
    rig.bot.command("/set gold_lots 0.5 yes")
    assert rig.bot.command("/set gold_lots_strong 0.05").startswith("Gold lots for a strong case is now: 0.05.")
    asked = rig.bot.command("/set gold_lots_strong 0")  # "the same" as the usual size: ten times what it was
    assert asked.startswith("Gold lots for a strong case: from 0.05 to the same (0.50).\nThat can lose more money")
    assert asked.buttons[0][0] == ("Yes, change it", "~" + marked(rig, "set gold_lots_strong 0 yes"))
    assert rig.bot.s.get("gold_lots_strong") == 0.05
    assert rig.bot.command("/set gold_lots_strong 0.04").startswith("Gold lots for a strong case is now: 0.04.")
    assert rig.bot.command("/set gold_lots_strong 0.3").endswith("Change it?")  # more than it was, if less than usual
    rig.bot.command("/set gold_lots_strong 0 yes")
    assert rig.bot.command("/set gold_lots_strong 0.5").startswith("Gold lots for a strong case is now: 0.50.")
    assert rig.bot.command("/set gold_lots_strong 0.51").endswith("Change it?")
    assert rig.bot.command("/set gold_lots_strong 0.3").startswith("Gold lots for a strong case is now: 0.30.")
    assert rig.bot.command("/set gold_lots_strong 0").endswith("Change it?")
    # Going back to config.toml counts both sizes as they would be then. There gold is sized by risk, which is
    # less than the usual size and more than the one for a strong case ...
    rig.bot.command("/set gold_lots_strong 0.05")
    assert rig.bot.s.changed() == {"gold_lots": 0.5, "gold_lots_strong": 0.05}
    asked = rig.bot.command("/mode config")
    assert asked == ("As in config.toml would raise:\n  Gold lots for a strong case: from 0.05 to the same (sized by "
                     "risk, up to 0.33 lots today)\nThat can lose more money than now. Change it?")
    # ... as it is when the usual size alone goes back to a size by risk.
    asked = rig.bot.command("/set gold_lots 0")
    assert asked == ("Gold lots: from 0.50 to sized by risk (up to 0.33 lots today). A strong case is 0.05 lots now, "
                     "and would be sized by risk as well.\nThat can lose more money than now. Change it?")
    rig.bot.command("/set gold_lots_strong 0.33 yes")  # as big as that already
    assert rig.bot.command("/set gold_lots 0").startswith("Gold lots is now: sized by risk.")
    # A size for a strong case counts for nothing while gold is sized by risk: no question. It is named
    # when gold gets a size.
    assert rig.bot.command("/set gold_lots_strong 0.6").startswith("Gold lots for a strong case is now: 0.60.")
    asked = rig.bot.command("/set gold_lots 0.05")
    assert asked == ("Gold lots: from sized by risk to 0.05. A strong case would be 0.60 lots.\n"
                     "That can lose more money than now. Change it?")
    assert rig.bot.command("/set gold_lots 0.6") == ("Gold lots: from sized by risk to 0.60.\n"
                                                     "That can lose more money than now. Change it?")
    # The same when config.toml has such a size and none for gold, and going back to it brings the size back.
    rig.bot.m = dataclasses.replace(rig.cfg.mt5, gold_lots_strong=0.6)
    assert rig.bot.command("/set gold_lots_strong").startswith("Gold lots for a strong case: 0.60\n")
    assert rig.bot.command("/set gold_lots_strong 0").startswith("Gold lots for a strong case is now: the same.")
    assert rig.bot.command("/set gold_lots_strong").startswith(
        "Gold lots for a strong case: the same (sized by risk, up to 0.33 lots today)\n")
    assert rig.bot.s.changed() == {"gold_lots_strong": 0.0}
    assert rig.bot.command("/mode config").startswith("All settings are as in config.toml again.")
    # ... and here it has a size of its own, which the strong case would then take as well.
    rig.bot.m = dataclasses.replace(rig.cfg.mt5, gold_lots=0.2, gold_lots_strong=0.0)
    rig.bot.command("/set gold_lots 0.5 yes")
    rig.bot.command("/set gold_lots_strong 0.05")
    assert rig.bot.s.default("gold_lots") == 0.2 and rig.bot.s.changed() == {"gold_lots": 0.5, "gold_lots_strong": 0.05}
    asked = rig.bot.command("/mode config")
    assert asked == ("As in config.toml would raise:\n  Gold lots for a strong case: from 0.05 to the same (0.20)\n"
                     "That can lose more money than now. Change it?")
    rig.bot.command("/set gold_lots_strong 0.3 yes")
    assert rig.bot.command("/mode config").startswith("All settings are as in config.toml again.")
    rig.bot.command("/set gold_lots 0.1")
    assert rig.bot.command("/mode config").startswith("As in config.toml would raise:\n  Gold lots: from 0.10 to 0.20\nThat")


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

    monkeypatch.setitem(sys.modules, "MetaTrader5", metatrader())
    plain = Terminal().account()
    assert plain.trade_allowed and not plain.locked and not plain.contest and not plain.real
    for mode, button, allowed, expert, want in ((0, True, False, True, (False, True, False)),   # a read-only password
                                                (0, True, True, False, (False, True, False)),   # the broker says no
                                                (0, False, True, True, (False, False, False)),  # the button is off
                                                (0, False, False, False, (False, False, False)),
                                                (1, True, True, True, (True, False, True)),     # a competition
                                                (2, True, True, True, (True, False, False))):
        module = metatrader()
        info = module.account_info()
        info.trade_mode, info.trade_allowed, info.trade_expert = mode, allowed, expert
        module.terminal_info = lambda button=button: types.SimpleNamespace(trade_allowed=button, connected=True)
        monkeypatch.setitem(sys.modules, "MetaTrader5", module)
        account = Terminal().account()
        assert (account.trade_allowed, account.locked, account.contest) == want and account.real == (mode == 2)
    for more, credit in (({"credit": 1500.0}, 1500.0), ({}, 0.0), ({"credit": None}, 0.0)):  # not every build tells
        monkeypatch.setitem(sys.modules, "MetaTrader5", metatrader(**more))
        account = Terminal().account()
        assert account.credit == credit and account.equity == 5000.0 and account.hedging and not account.real


def test_a_yes_sent_before_its_question_could_be_read_is_no_answer_to_it(rig, monkeypatch):
    """Messages that the bot reads together were all sent before it answered the first of
    them. A question that one of them makes it ask takes no yes from the rest."""
    def together(*sent):
        before = len(rig.said)
        for text in sent:
            press(rig, text) if text.startswith("~") else rig.type(text)
        rig.tick(new_candle=False)
        return rig.said[before:]

    rig.tick()
    assert mt5_module.EARLY == ("That yes was sent before my question, so it is no answer to it. To make the change, "
                                "press the button under the question, or send yes again.")
    said = together("/set max_trade_risk 10%", "yes", "/yes")
    assert said[0].endswith("Change it?") and said[1:] == [mt5_module.EARLY] * 2 and rig.bot.s.changed() == {}
    assert rig.bot.pending[1] == "/" + marked(rig, "set max_trade_risk 0.1 yes")  # the question still stands
    assert say(rig, "yes")[0].startswith("Most one trade may lose is now: 10%.")  # and a yes sent after it counts
    # A yes that is out of date makes the bot ask anew. A second one sent along with it has not seen
    # the new question, and neither has one sent along with a press of the old button.
    asked = say(rig, "/set max_trade_risk 20%")[0]
    monkeypatch.setattr(mt5_module, "minute", lambda: MINUTE + 11)
    for first in ("yes", asked.buttons[0][0][1]):
        said = together(first, "yes")
        assert said[0].startswith(mt5_module.OLD + "Most one trade may lose: from 10% to 20%"), first
        assert said[1:] == [mt5_module.EARLY] and rig.bot.s.get("max_trade_risk") == 0.1, first
        assert rig.bot.pending[1] == "/" + marked(rig, "set max_trade_risk 0.2 yes")
    # Once another message has closed the question, a yes sent along is for nothing, as ever.
    said = together(asked.buttons[0][0][1], "/sizes", "yes")
    assert said[2:] == [CLOSED] and rig.bot.s.get("max_trade_risk") == 0.1
    # A no closes the question whenever it was sent.
    said = together(asked.buttons[0][0][1], "no")
    assert said[1].startswith("Nothing was changed.") and rig.bot.pending == mt5_module.OVER
    # With a question about a trade open as well, such a yes is for neither.
    rig.plans = {"swing": Setup(1, 2.0, 0, "nearly")}
    rig.tick()
    rig.plans = {}
    said = together("/set max_trade_risk 20%", "yes")
    assert said[1:] == ["Which one? For the setting, press the button under it." + TRADE.format("yes")]
    assert rig.opened() == [] and rig.bot.s.get("max_trade_risk") == 0.1
    # A question that was there to be read before takes a yes that comes with other messages.
    said = together("yes 1", "/set max_trade_risk 20%")
    assert said[-2] == f"Taking it: swing {GOLD}." and said[-1].endswith("Change it?")
    said = together("yes", "yes")
    assert said[0].startswith("Most one trade may lose is now: 20%.") and said[1:] == [CLOSED]


def test_a_yes_that_does_not_count_leaves_no_other_yes_behind(rig):
    """Where the yes under a question is out of date, the change is asked about anew: whatever
    else stands after its value."""
    rig.tick()
    tag = rig.bot._tag()
    for data, why, asks in (
            (f"~set max_trade_risk 0.2 yes yes {tag}", mt5_module.OLD, "Most one trade may lose: from 5% to 20%"),
            (f"~set max_trade_risk 0.2 yes yes {tag}0000{MINUTE:x}", mt5_module.AGAIN, "Most one trade may lose: from"),
            (f"~mode aggressive yes yes {tag}0000", mt5_module.OLD, "Aggressive gold would set:"),
            (f"~mode aggressive yes yes {tag}0000{MINUTE:x}", mt5_module.AGAIN, "Aggressive gold would set:")):
        press(rig, data)
        rig.tick(new_candle=False)
        assert rig.said[-1].startswith(why + asks) and rig.bot.s.changed() == {}, data
        assert rig.bot.pending[1].startswith("/" + data[1:].split(" yes")[0] + " yes @"), data


def test_a_yes_after_a_change_that_asked_nothing_is_for_no_trade(rig):
    """Lowering a setting, or going back to config.toml where that raises nothing, is done
    without a question. The owner who sends yes on top of it meant the setting."""
    rig.plans = {"swing": Setup(1, 2.0, 0, "nearly")}
    rig.tick()
    rig.plans = {}
    for text, done in (("/set trail_always on", "Trailing stop on every trade is now: on."),
                       ("/mode config", "All settings are as in config.toml again."),
                       ("/set max_trade_risk 1%", "Most one trade may lose is now: 1%."),
                       ("/set size lots", "Size of every trade was not changed:"),
                       ("/mode quiet", "Settings. Press one to change it.")):
        assert say(rig, text)[0].startswith(done) and rig.bot.pending == mt5_module.OVER, text
        assert say(rig, "yes") == [CLOSED + TRADE.format("yes")] and say(rig, "no") == [CLOSED + TRADE.format("no")]
        assert rig.opened() == [] and list(rig.bot.questions) == [1], text
    # Looking at the settings changes nothing and asks nothing: a yes after it is for the trade.
    for text in ("/set", "/set size", "/mode", "/settings"):
        say(rig, text)
        assert rig.bot.pending is None, text
    assert say(rig, "yes")[-1] == f"Taking it: swing {GOLD}."


def test_an_update_tells_of_the_style_it_adds_and_real_money_waits_for_its_owner(defaults, monkeypatch, tmp_path):
    def new(rig):
        return [s for s in rig.said if s.startswith("New in this version")]

    monkeypatch.setenv("I_ACCEPT_LIVE_TRADING_RISK", "yes")
    about = "New in this version: SWING, the long view: trend following on daily candles, held for weeks, on BTC and gold only. "
    # A demo account that the version before this one traded on, which had four styles.
    rig = Rig(defaults, monkeypatch, shipped=True)
    rig.bot.store.set(account="7@Broker-Demo")
    rig.tick()
    rig.tick()
    assert new(rig) == [about + "It is on like the other styles, and /off swing switches it off."]
    assert not rig.bot.off("swing") and "starts with the Aggressive gold settings" in rig.said[rig.said.index(new(rig)[0]) - 1]
    again = Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram)
    again.tick()
    rig.terminal.login = 8  # and no such message on an account that the bot meets for the first time
    again.tick()
    assert len(new(rig)) == 1 and not again.off("swing")
    # Real money is not traded by a style that its owner has not heard of: there it waits to be switched on.
    real = Rig(defaults, monkeypatch, shipped=True)
    real.terminal.real = True
    real.bot.store.set(account="7@Broker-Demo")
    teach(real, tmp_path, swing=lesson(GOOD))
    real.plans = {"swing": Setup(1, 2.0, 0.0)}
    real.tick()
    real.tick()
    assert new(real) == [about + "On this real account it starts switched off, and /on swing switches it on."]
    assert real.bot.off("swing") and real.opened() == [] and real.bot.s.changed() == {}
    assert "Styles: nitro on, moderate on, sniper on, ema on, swing OFF" in real.bot.status()
    real.bot.command("/on swing")
    real.tick()
    assert [s[1] for s in real.opened()] == [GOLD] and len(new(real)) == 1
    # A real account that the bot meets for the first time has all five, as the README describes them.
    first = Rig(defaults, monkeypatch, shipped=True)
    first.terminal.real = True
    first.tick()
    assert new(first) == [] and not first.bot.off("swing")


def test_a_trailing_stop_that_the_switch_keeps_off_is_said_where_one_is_set(defaults, monkeypatch):
    off = " Trailing stops are switched off (/off trail), so no stop-loss follows the price until you send /on trail."
    rig = Rig(defaults, monkeypatch, shipped=True)
    rig.bot.store.set(**{"off:trail": "1"})
    rig.tick()
    told = [s for s in rig.said if "starts with the Aggressive gold settings" in s]
    assert len(told) == 1 and "trailing stop on every trade on." in told[0] and off + " No real money is at risk here." in told[0]
    assert rig.bot.command("/set trail_tight on").startswith("Tighter trailing stop is now: on." + off + "\n")
    assert rig.bot.command("/set trail_tight off").startswith("Tighter trailing stop is now: off.\n")
    assert rig.bot.command("/set max_trade_risk 1%").startswith("Most one trade may lose is now: 1%.\n")
    assert rig.bot.command("/set trail_always on").startswith("Trailing stop on every trade is now: on." + off + "\n")
    rig.bot.command("/mode config yes")
    assert rig.bot.command("/mode aggressive yes").startswith("Aggressive gold is on." + off + "\n")
    rig.bot.command("/on trail")
    assert rig.bot.command("/set trail_always on").startswith("Trailing stop on every trade is now: on.\n")
    assert rig.bot.command("/mode aggressive yes").startswith("Aggressive gold is on.\n")
    plain = Rig(defaults, monkeypatch, shipped=True)
    plain.tick()
    assert "Trailing stops are switched off" not in "".join(plain.said)

