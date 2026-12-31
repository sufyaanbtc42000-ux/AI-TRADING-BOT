"""The backtest on the broker's prices, what is learnt from it, and the argument about trades."""

import dataclasses
import json
import sys
import types

import pytest
from test_mt5 import GOLD, FakeTerminal, Rig  # noqa: F401

from bot import __main__ as cli
from bot import mt5 as mt5_module, mt5test, styles
from bot.judge import Lesson, Record, debate
from bot.mt5 import Mt5Bot, counts
from bot.mt5test import MOVERS, TIGHT, Known, Study, Trade, longer_trend, record, simulate, timetable, trailed
from bot.styles import MODERATE, NITRO, Setup
from bot.telegram import Message, Telegram
from bot.terminal import Answer, Closed, Costs, Mt5Error, Position, Terminal

GOOD, BAD = Record(200, 60, 40.0, 15.0, -10.0), Record(200, 60, -40.0, -15.0, -50.0)
FEW, FLAT = Record(5, 3, 4.0, 2.0, -1.0), Record(200, 60, 2.0, 1.0, -20.0)
BETTER = Record(210, 90, 60.0, 30.0, -8.0)
DAY, QUARTER = 86400, 900


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(mt5_module, "MOMENT", 0)
    monkeypatch.setattr(mt5test, "PAUSE", 0)


@pytest.fixture
def rig(defaults, monkeypatch):
    return Rig(defaults, monkeypatch)


def lesson(all_=GOOD, against=FEW, trail=BAD):
    return Lesson(all_, against, trail)


def book(tmp_path, code="pass"):
    return Study(tmp_path / "data" / "lessons.json", [sys.executable, "-c", code])


def teach(rig, tmp_path, crypto=False, server="Broker-Demo", missing=(), **lessons):
    """Give the bot lessons about gold, as if a backtest had just been done."""
    study = rig.bot.study = rig.bot.study or book(tmp_path)
    found = {f"{style}:{GOLD}": one for style, one in lessons.items()}
    study.known[server] = Known(mt5test.time.time(), found, dict(missing))
    rig.bot.store.set(**{"off:crypto": "" if crypto else "1"})


def raw(*parts, server="Broker-Demo", missing=None, at=None):
    """A result of study(), with these lessons in it."""
    return {"server": server, "at": at or mt5test.time.time(), "missing": missing or {}, "lessons": {
        key: {k: dataclasses.asdict(v) for k, v in vars(one).items()} for key, one in parts}}


# The argument ------------------------------------------------------------------


def test_the_judge_weighs_the_evidence():
    def ruling(found, trend=1, live=None):
        return debate(found, "gold", 1, trend, live).ruling

    assert ruling(lesson(GOOD)) == ruling(lesson(GOOD), -1) == ruling(lesson(GOOD), 0) == "take"
    assert ruling(lesson(BAD)) == ruling(lesson(BAD), 0) == "leave"
    assert ruling(lesson(GOOD, against=BAD), -1) == ruling(lesson(FLAT, against=BAD), -1) == "leave"
    assert ruling(lesson(FLAT)) == ruling(lesson(FEW)) == "take" and ruling(lesson(FEW), -1) == "ask"
    assert Lesson(Record(200, 60, 40.0, -1.0, -10.0), FEW, FEW).grade == "unclear"  # it stopped working


def test_a_result_close_to_zero_counts_as_luck_either_way():
    def grade(total, trades=200):
        return Lesson(Record(trades, 60, total, 1.0, -10.0), FEW, FEW).grade

    assert [grade(r) for r in (-10.0, -9.9, 0.0, 9.9, 10.0)] == ["loses", "weak", "weak", "unclear", "works"]
    weak = lesson(Record(200, 60, -2.0, 1.0, -20.0))
    assert [debate(weak, "gold", 1, trend, None).ruling for trend in (1, 0, -1)] == ["ask", "leave", "leave"]
    assert grade(-9.9, 29) == grade(29.0, 29) == "unknown" and grade(-10.0, 12) == "loses"
    assert grade(-9.9, 650) == "weak" and grade(-10.0, 650) == "loses"  # little per trade, but too much in all
    # The same goes for its trades against the longer trend.
    points = [debate(lesson(GOOD, Record(200, 60, r, 0.0, -10.0)), "gold", 1, -1, None).points for r in (-10.0, -9.9, 9.9, 10.0)]
    assert points == [2 - 9, 2 - 1, 2 - 1, 2 + 1]


def test_what_is_not_known_never_speaks_for_a_trade():
    untested = debate(None, MOVERS, 1, 0, None)
    assert untested.ruling == "ask" and "not tested on the biggest movers" in untested.text()
    assert debate(None, GOLD, 1, 0, (12, 2, -90.0)).ruling == "leave"
    blind = debate(lesson(FLAT), GOLD, 1, 0, None)
    assert blind.ruling == "ask" and "the longer trend is not known" in blind.text()


def test_a_few_good_trades_do_not_outweigh_the_backtest():
    def ruling(found, live, trend=1):
        return debate(found, "gold", 1, trend, live).ruling

    good, bad, few = (12, 9, 90.0), (12, 2, -90.0), (9, 9, 90.0)
    weak = lesson(Record(200, 60, -2.0, 1.0, -20.0))
    assert ruling(None, good) == ruling(weak, good) == "ask" and ruling(lesson(BAD), good) == "leave"
    assert ruling(lesson(GOOD, against=BAD), good, -1) == "leave"
    assert "Bull: this style's own trades: 12, 9 won, +90.00" in debate(None, "gold", 1, 0, good).text()
    # They tip the balance where the backtest leaves it open.
    assert [ruling(lesson(FLAT), live, -1) for live in (None, few, good, bad)] == ["ask", "ask", "take", "leave"]


def test_an_untested_style_asks_although_its_own_trades_did_well(rig, tmp_path):
    rig.bot.study = book(tmp_path, "import time; time.sleep(30)")
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.terminal.past = [Closed(n, GOLD, 1, mt5_module.MAGIC + 1, 5.0, 100 + n) for n in range(12)]
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    rig.bot.study.process.kill()
    rig.bot.study.process.wait()
    assert rig.opened() == [] and "NITRO asks" in rig.said[-1]


def test_a_style_that_lost_money_in_the_backtest_is_left_alone(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(BAD), ema=lesson(GOOD))
    rig.plans = {"nitro": Setup(1, 2.0, 4.0), "ema": Setup(1, 2.0, 0)}
    rig.tick()
    rig.tick()
    assert [s[6] for s in rig.opened()] == [mt5_module.MAGIC + 4]
    left = [s for s in rig.said if "the judge left it" in s]
    assert len(left) == 1 and f"Bear: lost money in the backtest on {GOLD} (200 trades" in left[0]
    took = next(s for s in rig.said if "EMA took a trade" in s)
    assert f"Bull: made money in the backtest on {GOLD}" in took
    assert "Judge: leave it" in rig.bot.command("/why") and "Judge: take it" in rig.bot.command("/why")
    assert f"NITRO (15m candles): not on {GOLD} (held back by the judge: it lost money in the backtest)" in rig.bot.status()
    rig.bot.command("/off judge")
    assert f"NITRO (15m candles): looking for a trade on {GOLD}" in rig.bot.status()
    rig.tick()
    assert mt5_module.MAGIC + 1 in [s[6] for s in rig.opened()]


def test_lessons_on_disk_count_from_the_first_round(rig, tmp_path):
    book(tmp_path).save(raw((f"nitro:{GOLD}", lesson(BAD)), (f"nitro:{MOVERS}", lesson(BAD))))
    rig.bot.study = book(tmp_path)  # a bot that has only just started
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.opened() == [] and rig.bot.study.process is None
    assert not any("backtest is done" in s for s in rig.said)  # old news


def test_all_coins_share_one_lesson(rig, tmp_path):
    teach(rig, tmp_path, crypto=True)
    rig.bot.study.known["Broker-Demo"].lessons[f"nitro:{MOVERS}"] = lesson(BAD)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    assert rig.opened() == [] and "not tested on XAUUSD.s" in next(s for s in rig.said if "NITRO asks" in s)
    assert "lost money in the backtest on the biggest movers" in rig.bot.command("/why")


def test_a_close_argument_is_put_to_the_owner_with_buttons(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(FLAT))
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    whole = rig.terminal.bars
    rig.terminal.bars = lambda s, tf, n: (
        [[i, 0, 0, 0, 200.0 - i * 0.1] for i in range(n)] if n == mt5test.HIGHER_BARS else whole(s, tf, n)
    )
    rig.tick()
    asked = rig.said[-1]
    assert rig.opened() == [] and "It asks because the bear has the better argument." in asked
    assert "Bear: showed no clear profit" in asked and "goes against the longer trend" in asked
    assert asked.buttons == [[("Take it", "yes 1"), ("Leave it", "no 1")]]
    rig.updates.append({"update_id": 1, "callback_query": {"id": "9", "data": "yes 1", "message": {"chat": {"id": 42}}}})
    rig.tick(new_candle=False)
    assert len(rig.opened()) == 1
    rig.updates.append({"update_id": 2, "callback_query": {"id": "9", "data": "pause", "message": {"chat": {"id": 7}}}})
    rig.tick(new_candle=False)
    assert rig.bot.store.get("halted") == ""  # pressed in another chat


def test_the_longer_candles_are_asked_for_again_before_they_count_as_missing(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(FLAT, against=BAD))
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    whole, answers = rig.terminal.bars, []
    falling = [[i, 0, 0, 0, 200.0 - i * 0.1] for i in range(300)]

    def bars(symbol, timeframe, count):
        if count != mt5test.HIGHER_BARS:
            return whole(symbol, timeframe, count)
        answers.append(1)
        if len(answers) == 1:
            raise Mt5Error("not loaded")
        return [] if len(answers) == 2 or gone else falling

    rig.terminal.bars, gone = bars, False
    rig.tick()
    assert "has lost money there" in rig.bot.command("/why") and len(answers) == 3
    gone = True
    rig.tick()
    assert rig.opened() == [] and "the longer trend is not known" in rig.said[-1] and "NITRO asks" in rig.said[-1]


def test_question_numbers_go_on_after_a_restart(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.tick()
    again = mt5_module.Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram)
    assert again.asked == 1 and "no open question" in again.command("/yes 1")


# Trailing and resting ------------------------------------------------------------


def test_the_trailing_stop_only_ever_comes_nearer():
    # Three quarters of the stop distance ahead: to the entry price. The whole distance ahead:
    # a quarter of the best profit is kept.
    assert trailed(1, 100, 2, 101.25, 98) == 98 and trailed(1, 100, 2, 101.5, 98) == 100
    assert trailed(1, 100, 2, 101.75, 98) == 100 and trailed(1, 100, 2, 102, 98) == 100.5
    assert trailed(1, 100, 2, 107, 100) == 101.75
    assert trailed(1, 100, 2, 103, 105) == 105 and trailed(1, 100, 2, 101.5, 100.5) == 100.5
    assert trailed(-1, 100, 2, 97, 102) == 99.25 and trailed(-1, 100, 2, 99, 102) == 102
    assert trailed(-1, 100, 2, 98.5, 102) == 100 and trailed(-1, 100, 2, 97, 99) == 99
    # Prices are sums of points. One that is the whole distance ahead counts as that, although the
    # sum comes out a hair short of it, and one that is a point short of it does not.
    entry, first = 2243.28, 2243.28 - 2226.95
    assert 2259.61 - entry < first and trailed(1, entry, first, 2259.61, entry) == pytest.approx(2247.3625)
    assert trailed(1, entry, first, 2259.60, entry) == entry
    assert 2243.28 - 2230.03 < 0.75 * (2260.95 - 2243.28) < 2243.28 - 2230.02  # between two prices
    assert trailed(-1, entry, 2260.95 - entry, 2230.03, 2260.95) == 2260.95
    assert trailed(-1, entry, 2260.95 - entry, 2230.02, 2260.95) == entry
    # The same at three quarters of the way, bought and sold: 4.23 of 5.64 is there, 4.22 is not.
    assert 2004.23 - 2000 < 0.75 * (2000 - 1994.36) and trailed(1, 2000.0, 2000 - 1994.36, 2004.23, 1994.36) == 2000
    assert trailed(1, 2000.0, 2000 - 1994.36, 2004.22, 1994.36) == 1994.36
    assert 2000 - 1995.77 < 0.75 * (2005.64 - 2000) and trailed(-1, 2000.0, 2005.64 - 2000, 1995.77, 2005.64) == 2000
    assert trailed(-1, 2000.0, 2005.64 - 2000, 1995.78, 2005.64) == 2005.64
    # The hair is far thinner than the smallest step of any price: here a quarter of a step is missing.
    assert trailed(1, 3432.35945, 3432.35945 - 3432.35342, 3432.36397, 3432.35342) == 3432.35342
    assert trailed(1, 3432.35945, 3432.35945 - 3432.35342, 3432.36398, 3432.35342) == 3432.35945
    assert 2000.07 - 1996.51 < 2003.63 - 2000.07  # sold, and the whole distance ahead but for a hair
    assert trailed(-1, 2000.07, 2003.63 - 2000.07, 1996.51, 2000.07) == pytest.approx(1999.18)
    assert trailed(-1, 2000.07, 2003.63 - 2000.07, 1996.52, 2000.07) == 2000.07


def test_the_tighter_stop_keeps_its_share_from_four_tenths_of_the_distance():
    assert trailed(1, 100, 2, 100.75, 98, TIGHT) == 98 and trailed(1, 100, 2, 101, 98, TIGHT) == 100.25
    assert trailed(1, 100, 2, 104, 100.25, TIGHT) == 101 and trailed(1, 100, 2, 101, 101, TIGHT) == 101
    assert trailed(-1, 100, 2, 99.25, 102, TIGHT) == 102 and trailed(-1, 100, 2, 99, 102, TIGHT) == 99.75


class Market:
    """Gold on a clock: candles that have finished, and a position opened during the next one."""

    def __init__(self, rig, doubt="", late=5, before=None, side=1, style="nitro", stop=2.0):
        """`before` is how far the running candle had already gone when the trade was opened."""
        self.step = mt5test.SECONDS[styles.STYLES[style].timeframe]
        self.rig, self.now = rig, 1_000 * self.step
        rig.plans = {style: Setup(side, stop, 0, doubt)}
        rig.bars = rig.terminal.bars = lambda s, tf, n: self.candles
        self.candles = [[self.now - self.step, 100, 101, 99, 100.0]]
        rig.terminal.running = before and [self.now, 100, max(before, 100), min(before, 100), 100.0]
        rig.tick()
        if doubt:
            rig.bot.command("/yes")
        rig.plans = {}
        rig.terminal.open_positions[0] = dataclasses.replace(rig.terminal.open_positions[0], time=self.now + late)

    def finish(self, high, price, low=99):
        """One more candle finishes, with this high, and the price is there now."""
        self.candles = [*self.candles, [self.now, 100, high, low, price]]
        self.now += self.step
        self.rig.terminal.price[GOLD] = (price, price + 0.1)
        self.rig.tick()

    @property
    def position(self):
        return self.rig.terminal.open_positions[0]


def test_the_stop_follows_only_where_the_backtest_favours_it(rig, tmp_path):
    for trail, stop in ((BAD, 98.1), (BETTER, 101.32)):  # a quarter of the 4.9 it was ahead
        rig.terminal.open_positions.clear()
        teach(rig, tmp_path, nitro=lesson(GOOD, trail=trail))
        rig.terminal.price[GOLD] = (100.0, 100.1)
        market = Market(rig)
        market.finish(105.0, 104.0)
        assert market.position.sl == stop
    assert any(s.startswith("NITRO moved the stop-loss of XAUUSD.s from 98.1 to 101.32, which keeps +122.00 USD "
                            "of its profit. That is its entry price or better") for s in rig.said)
    ticket = market.position.ticket
    market.finish(110.0, 102.0)  # it already fell back below where the stop belongs
    assert rig.terminal.sent[-1] == ("close", GOLD, ticket)
    assert any(f"CLOSED nitro {GOLD} long: +12.50 USD (trailing stop)" in s for s in rig.said)
    assert str(ticket) not in rig.bot.store.get("notes")  # nothing is kept about a closed trade


def test_a_trade_is_followed_from_its_start_or_not_at_all(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BAD))
    market = Market(rig)
    market.finish(104.0, 103.0)
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))  # a new backtest favours it now
    market.finish(103.0, 99.0)
    assert market.position.sl == 98.1  # not closed at the market, as following it late would do
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    market = Market(rig)
    market.finish(100.5, 100.2)
    rig.bot.store.set(notes="{}")  # as for a trade from before the update
    market.finish(110.0, 109.0)
    assert market.position.sl == 98.1
    # One that was followed, and then was not for a while, is followed again by what the price does from then on.
    again(rig)
    market = Market(rig)
    market.finish(100.5, 100.2)
    rig.bot.command("/off trail")
    market.finish(104.0, 103.0)
    rig.bot.command("/on trail")
    market.finish(103.0, 99.0)
    assert market.position.sl == 98.1  # nor is it closed for where the price was in the meantime
    market.finish(103.0, 100.0)  # the candle that was running when the switch came back
    assert market.position.sl == 98.1
    market.finish(102.2, 101.9)
    assert market.position.sl == 100.62


def again(rig):
    rig.terminal.open_positions.clear()
    rig.terminal.price[GOLD] = (100.0, 100.1)
    rig.bot.store.set(**{"seen:nitro:" + GOLD: ""})


def test_what_the_price_did_before_a_trade_was_opened_does_not_move_its_stop(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))
    # Opened well into a candle: after a late yes, or on a coin that only then became a mover.
    for doubt in ("a shallow pullback", ""):
        market = Market(rig, doubt=doubt, late=300, before=105.0)
        market.finish(105.0, 104.0)  # no higher than it had been before the trade
        assert market.position.sl == 98.1
        market.finish(104.2, 104.0)
        assert market.position.sl == 101.12  # by that candle's 104.2 alone
        again(rig)
    market = Market(rig, late=300, before=95.0, side=-1)
    market.finish(101.0, 96.0, low=95.0)  # no lower than it had been before the trade
    assert market.position.sl == 102.0
    market.finish(101.0, 96.0, low=95.5)
    assert market.position.sl == 98.88
    again(rig)
    market = Market(rig, late=600, before=100.4)  # trading paused for a while when the candle began
    market.finish(105.0, 104.0)  # it went higher with the trade open
    assert market.position.sl == 101.32
    again(rig)
    market = Market(rig, late=600, before=99.6, side=-1)
    market.finish(101.0, 96.0, low=95.0)
    assert market.position.sl == 98.75


def test_a_trade_that_was_not_seen_being_opened_is_followed_from_its_second_candle(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))
    market = Market(rig)
    assert json.loads(rig.bot.store.get("notes")) == {
        str(market.position.ticket): {"risk": 200.0, "bar": market.now, "before": 100.0}}
    rig.bot.store.set(notes="{}")  # as if the order had got no clear answer
    market.finish(105.0, 104.0)
    assert market.position.sl == 98.1
    market.finish(104.2, 104.0)
    assert market.position.sl == 101.12
    rig.terminal.outcomes[market.position.ticket] = (5.0, "stop-loss")
    again(rig)
    market.candles = [[market.now, 100, 101, 99, 100.0]]
    rig.plans, rig.terminal.running = {"nitro": Setup(1, 2.0, 0)}, []  # MetaTrader has no running candle to show
    rig.terminal.answers = [Answer(10009, "done"), Answer(10008, "placed"), None]  # then no order's number, then no answer
    kept = []
    for _ in rig.terminal.answers[:]:
        rig.tick(new_candle=False)
        kept.append(json.loads(rig.bot.store.get("notes")))
        rig.terminal.open_positions.clear()
        rig.terminal.running = None
        rig.bot.store.set(notes="{}", **{"seen:nitro:" + GOLD: ""})
    # What the trade risked is kept wherever the order has a number to keep it by.
    assert len(rig.opened()) == 4 and [list(notes.values()) for notes in kept] == [[{"risk": 200.0}], [], []]


def test_only_what_a_candle_did_with_the_trade_open_counts():
    note = {"bar": 900, "before": 105.0}
    assert counts(note, [900, 100, 105.5, 99, 104], 1) and not counts(note, [900, 100, 105.0, 99, 104], 1)
    low = {"bar": 900, "before": 95.0}
    assert counts(low, [900, 100, 101, 94.5, 96], -1) and not counts(low, [900, 100, 101, 95.0, 96], -1)
    assert not counts(note, [900, 100, 104.0, 99, 104], 1) and not counts(low, [900, 100, 101, 96.0, 96], -1)
    assert counts(note, [1800, 100, 101, 99, 100], 1)  # a later candle, when the first is too long ago to be shown
    assert not counts(note, [0, 100, 110, 99, 100], 1)
    assert not counts({}, [900, 100, 110, 99, 100], 1)  # opened by the version before this one


def test_a_stop_that_has_moved_is_called_a_trailing_stop(rig, tmp_path):
    teach(rig, tmp_path, nitro=lesson(GOOD, trail=BETTER))
    market = Market(rig)
    market.finish(105.0, 104.0)
    gone = rig.terminal.open_positions.pop()
    rig.terminal.outcomes[gone.ticket] = (30.0, "stop-loss")
    rig.tick(new_candle=False)
    assert any("+30.00 USD (trailing stop)" in s for s in rig.said)


def test_the_time_limit_counts_the_candle_of_the_entry(rig, monkeypatch):
    held = []
    monkeypatch.setattr(mt5_module, "leave", lambda style, bars, side, n: held.append(n) or "")
    market = Market(rig)
    held.clear()
    rig.tick(new_candle=False)
    market.finish(100.5, 100.2)
    market.finish(100.5, 100.2)
    assert held == [0, 1, 2]  # so 32 candles of 15 minutes are eight hours, as in the backtest


def test_a_style_rests_after_three_losses_in_a_row(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}

    def lose(profit=-200.0):
        rig.tick()
        pos = rig.terminal.open_positions.pop()
        rig.terminal.outcomes[pos.ticket] = (profit, "stop-loss")
        rig.tick(new_candle=False)

    for profit in (-200.0, -200.0, 400.0, -200.0, -200.0):
        lose(profit)
    assert not any("rests there" in s for s in rig.said)
    lose()
    assert sum("NITRO lost 3 times in a row" in s for s in rig.said) == 1
    rig.tick()
    assert len(rig.opened()) == 6 and "resting after losses" in rig.bot.status()
    rig.bot.command("/on nitro")
    rig.tick()
    assert len(rig.opened()) == 7
    rig.terminal.open_positions.clear()
    rig.bot.store.set(**{f"cool:nitro:{GOLD}": repr(mt5test.time.time() + 999), f"losses:nitro:{GOLD}": "2"})
    rig.terminal.login = 8  # another account starts with a clean sheet
    rig.tick()
    assert len(rig.opened()) == 8 and rig.bot.store.get(f"losses:nitro:{GOLD}") == ""


# Reports ---------------------------------------------------------------------------


def test_reports_from_the_brokers_history(rig):
    rig.tick()
    assert "No trade" in rig.bot.command("/profit")
    day = 86400 * 20000
    rig.terminal.past = [
        Closed(1, GOLD, 1, mt5_module.MAGIC + 1, -20.0, day), Closed(2, "BTCUSD", -1, mt5_module.MAGIC + 1, 50.0, day + 90000),
        Closed(3, GOLD, 1, mt5_module.MAGIC + 4, 5.0, day + 90001), Closed(4, GOLD, 1, 0, 999.0, day),  # not the bot's
    ]
    said = rig.bot.command("/profit")
    assert "NITRO: +30.00 USD, 1 of 2 won, average win 50.00, average loss 20.00" in said
    assert said.endswith("Total: +35.00 USD from 3 trades")  # and no line for open trades, as there are none
    assert "Total: +35.00 USD from 3 trades" in said and f"BTCUSD +50.00, {GOLD} -15.00" in said
    assert "2024-10-04: -20.00 USD, 0 of 1 won\n2024-10-05: +55.00 USD, 2 of 2 won" in rig.bot.command("/daily")
    assert rig.bot.command("/trades").count("\n") == 3
    assert rig.bot.command("/menu").buttons and rig.bot.command("/switches").buttons[0][0] == ("nitro: on", "~off nitro")
    # One trade is one trade, and what is open is counted apart: the bot's own, and no other.
    rig.terminal.past = rig.terminal.past[2:]
    rig.terminal.open_positions += [Position(7, GOLD, 1, 0.5, 100.0, 98.0, 0.0, mt5_module.MAGIC + 1, day, 12.5),
                                    Position(8, GOLD, 1, 0.5, 100.0, 98.0, 0.0, 0, day, 400.0)]
    assert rig.bot.command("/profit").endswith("Total: +5.00 USD from 1 trade\nOpen now: +12.50 USD in 1 trade")
    rig.terminal.open_positions.append(Position(9, "BTCUSD", -1, 0.5, 100.0, 102.0, 0.0, mt5_module.MAGIC + 4, day, -2.5))
    assert rig.bot.command("/profit").endswith("Open now: +10.00 USD in 2 trades")


def test_a_trade_can_be_closed_from_the_phone(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0), "sniper": Setup(1, 2.0, 4.0)}
    rig.tick()
    first = rig.terminal.open_positions[0].ticket
    assert rig.bot.command("/close").buttons[0][0][1] == f"close {first}"
    lost = rig.bot.command("/close 999")
    assert 'No open trade fits "999"' in lost and lost.buttons[0][0][1] == f"close {first}"
    assert len(rig.terminal.open_positions) == 2
    assert "closed" in rig.bot.command(f"/close {first}") and len(rig.terminal.open_positions) == 1
    assert "closed" in rig.bot.command("/close all") and rig.terminal.open_positions == []
    assert "no open trade" in rig.bot.command("/close all")
    rig.tick(new_candle=False)
    assert any("(closed by you)" in s for s in rig.said)


def test_trades_are_closed_by_every_name_an_owner_may_use(rig):
    rig.plans = {"nitro": Setup(1, 2.0, 4.0), "sniper": Setup(1, 2.0, 4.0)}

    def closed_by(text):
        rig.terminal.open_positions.clear()
        rig.tick()
        before = {(p.symbol, p.magic - mt5_module.MAGIC) for p in rig.terminal.open_positions}
        assert (GOLD, 1) in before and (GOLD, 3) in before and len(before) > 3
        rig.bot.command(text)
        return before - {(p.symbol, p.magic - mt5_module.MAGIC) for p in rig.terminal.open_positions}

    for text in ("/close XAUUSD", "/close gold", f"/close {GOLD.lower()}"):
        assert closed_by(text) == {(GOLD, 1), (GOLD, 3)}
    assert {style for _s, style in closed_by("/close nitro")} == {1}
    assert closed_by("/close sniper gold") == {(GOLD, 3)}
    assert all(symbol != GOLD for symbol, _s in closed_by("/close crypto"))


def test_one_trade_that_cannot_be_closed_does_not_keep_the_others_open(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0), "sniper": Setup(1, 2.0, 4.0)}
    rig.tick()
    prices = iter([Mt5Error("No price for XAUUSD.s"), (100.0, 100.1)])

    def tick(symbol):
        found = next(prices)
        if isinstance(found, Exception):
            raise found
        return found

    rig.terminal.tick = tick
    said = rig.bot.command("/close all")
    assert f"nitro {GOLD}: NOT closed, No price" in said and f"sniper {GOLD}: closed" in said


def test_a_trade_closed_in_parts_is_closed_to_the_end_or_reported_as_open(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()  # 1 lot
    rig.terminal.answers = [Answer(10010, "in part", 0.6), Answer(10009, "done", 0.4)]
    assert rig.bot.command("/close all") == f"nitro {GOLD}: closed" and rig.terminal.open_positions == []
    rig.tick()
    rig.terminal.answers = [Answer(10010, "in part", 0.6), Answer(10006, "rejected")]
    said = rig.bot.command("/close all")
    assert "NOT closed, only a part was closed, the rest is still open: rejected" in said
    assert rig.terminal.open_positions[0].volume == 0.4
    rig.terminal.answers = [Answer(10010, "in part")]  # and does not say how much
    assert "NOT closed, only a part was closed" in rig.bot.command("/close all")


def test_the_daily_report_comes_once_a_day(rig, monkeypatch):
    day = ["2026-12-28"]
    monkeypatch.setattr(mt5_module.Mt5Bot, "_today", staticmethod(lambda: day[0]))
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    rig.terminal.outcomes[rig.terminal.open_positions.pop().ticket] = (-20.0, "stop-loss")
    rig.terminal.equity = 9_980.0
    rig.plans = {}
    rig.tick()
    day[0] = "2026-12-29"
    rig.tick()
    rig.tick()
    reports = [s for s in rig.said if s.startswith("Daily report")]
    assert reports == ["Daily report for 2026-12-28: 1 trade closed, 0 won, -20.00 USD.\n"
                       "Equity 9,980.00 USD (-20.00 USD since that day began).\nSetups that day: taken (1)."]
    assert reports[0].buttons == [[("Why no trade?", "why"), ("Profit", "profit"), ("Menu", "menu")]]
    # The next day's report counts that day alone, and says so when nothing came up.
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly"), "moderate": Setup(1, 2.0, 0)}
    rig.bot.store.set(**{"off:ask": "1"})
    rig.tick()
    rig.tick()
    rig.plans = {}
    day[0] = "2026-12-30"
    rig.tick()
    assert rig.said[-1].endswith("\nSetups that day: it nearly fitted, and asking is switched off (2), taken (1).")
    day[0] = "2026-12-31"
    rig.tick()
    assert rig.said[-1].endswith("since that day began).\nNo style saw a setup that day.")
    # Counting afresh for /why leaves the day's count as it is, and so does a restart.
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.tick()
    rig.bot.command("/why new")
    rig.tick()
    again = Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram)
    rig.candle += 1
    again.tick()
    rig.plans = {}
    day[0] = "2027-01-01"
    again.tick()
    assert rig.said[-1].endswith("\nSetups that day: it nearly fitted, and asking is switched off (3).")
    # A bot that is stopped in the very round in which a day begins has begun that day's count all the same.
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.candle += 1
    again.tick()
    day[0] = "2027-01-02"
    again._limits(rig.terminal.account())
    assert rig.said[-1].endswith("\nSetups that day: it nearly fitted, and asking is switched off (1).")
    third = Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram)
    rig.plans = {}
    day[0] = "2027-01-03"
    third.tick()
    assert [s for s in rig.said if s.startswith("Daily report for 2027-01-02")][0].endswith(
        "\nNo style saw a setup that day.")


def test_the_first_daily_report_after_an_update_does_not_count_a_part_of_the_day(rig, monkeypatch):
    day = ["2026-12-28"]
    monkeypatch.setattr(mt5_module.Mt5Bot, "_today", staticmethod(lambda: day[0]))
    rig.bot.store.set(**{"off:crypto": "1", "off:ask": "1"})
    rig.tick()
    rig.bot.store.set(ends="")  # as a version before this one left it: nothing was counted that day
    bot = Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.candle += 1
    bot.tick()
    day[0] = "2026-12-29"
    rig.candle += 1
    bot.tick()
    assert rig.said[-1].endswith("since that day began).") and "Setups" not in rig.said[-1]
    rig.candle += 1
    bot.tick()
    day[0] = "2026-12-30"
    rig.candle += 1
    bot.tick()
    # The two candles of the 29th, and not the one of the day before as well.
    assert rig.said[-1].endswith("\nSetups that day: it nearly fitted, and asking is switched off (2).")
    rig.bot.store.set(ends="not a count")  # a record that cannot be read counts as none
    bot = Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram)
    day[0] = "2026-12-31"
    rig.candle += 1
    bot.tick()
    report = [s for s in rig.said if s.startswith("Daily report for 2026-12-30")]
    assert len(report) == 1 and report[0].endswith("since that day began).")


def test_the_daily_report_counts_a_setup_once_and_on_the_day_it_was_seen(rig, monkeypatch):
    day = ["2026-12-28"]
    monkeypatch.setattr(mt5_module.Mt5Bot, "_today", staticmethod(lambda: day[0]))
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {name: Setup(1, 2.0, 0, "nearly") for name in ("nitro", "moderate", "swing")}
    rig.tick()
    rig.plans = {}
    assert sorted(rig.bot.questions) == [1, 2, 3] and rig.bot.ends == {"put to you as a question": 3}
    # An answer takes the place of its question: one setup stays one.
    assert rig.bot.command("/yes 1").startswith("Taking it:") and rig.bot.command("/no 2").startswith("Left it:")
    assert rig.bot.ends == {"put to you as a question": 1, "taken with your yes": 1, "left at your word": 1}
    day[0] = "2026-12-29"
    rig.tick(new_candle=False)
    assert rig.said[-1].endswith("\nSetups that day: left at your word (1), put to you as a question (1), "
                                 "taken with your yes (1).")
    # An answer on the day after is no setup of that day. /why counts it all the same.
    assert rig.bot.command("/yes 3").startswith("Taking it:") and rig.bot.ends == {}
    taken = {"put to you as a question": 1, "taken with your yes": 1}
    assert [rig.bot.tally[name]["ends"] for name in ("swing", "nitro", "moderate")] == [  # questions 1, 2 and 3
        taken, {"put to you as a question": 1, "left at your word": 1}, taken]
    day[0] = "2026-12-30"
    rig.tick(new_candle=False)
    assert rig.said[-1].startswith("Daily report for 2026-12-29") and rig.said[-1].endswith(
        "\nNo style saw a setup that day.")
    # The only question of a day, once answered, leaves no question behind.
    rig.terminal.open_positions.clear()
    rig.plans = {"swing": Setup(1, 2.0, 0, "nearly")}
    rig.tick()
    rig.plans = {}
    assert rig.bot.command("/no 4").startswith("Left it:") and rig.bot.ends == {"left at your word": 1}
    day[0] = "2026-12-31"
    rig.tick(new_candle=False)
    assert rig.said[-1].endswith("\nSetups that day: left at your word (1).")


@pytest.mark.parametrize("kept", ["[1]", "5", '"x"', '{"taken": "2"}', '{"taken": null}', '{"taken": 1.5}',
                                  '{"taken": true}', "not a count"])
def test_a_record_of_the_day_that_is_no_count_is_begun_anew(rig, monkeypatch, kept):
    day = ["2026-12-28"]
    monkeypatch.setattr(mt5_module.Mt5Bot, "_today", staticmethod(lambda: day[0]))
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.tick()
    rig.bot.store.set(ends=kept, tally=json.dumps({"since": 5.0, "nitro": {"candles": 3}}))
    bot = Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram)
    assert bot.ends is None and bot.tally["nitro"] == {"candles": 3}  # what /why counts can still be read
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.candle += 1
    bot.tick()
    assert len(rig.opened()) == 1 and bot.tally["nitro"]["ends"] == {"taken": 1}
    rig.plans, day[0] = {}, "2026-12-29"
    rig.candle += 1
    bot.tick()
    assert rig.said[-1].startswith("Daily report for 2026-12-28") and "Setups" not in rig.said[-1]
    assert bot.ends == {} and bot.store.get("day") == "2026-12-29"
    rig.bot.store.set(tally="[1]")  # and a count for /why that is none is begun anew as well
    assert Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram).tally == {}


def test_buttons_reach_telegram():
    telegram, sent = Telegram("t", "42", "[MT5] "), []
    telegram.call = lambda method, **params: sent.append(params) or {"ok": True}
    telegram.send(Message("Well?", [[("Yes", "yes 1")]]))
    telegram.send("plain")
    telegram.flush()
    assert sent[0]["text"] == "[MT5] Well?" and "reply_markup" not in sent[1]
    assert sent[0]["reply_markup"] == {"inline_keyboard": [[{"text": "Yes", "callback_data": "yes 1"}]]}


# The backtest ------------------------------------------------------------------------


@pytest.fixture
def past(defaults, monkeypatch):
    """Run a style over flat candles followed by the given (open, high, low, close), with a
    signal on the last flat one and on any other candle named in `signals`."""
    def run(moves, style=NITRO, signals=(0,), plan=Setup(1, 1.0, 2.0), costs=Costs(0.0), leaves=(), **more):
        first = 700
        bars = [[i * 900, 100.0, 101.0, 99.0, 100.0] for i in range(first)]
        bars += [[(first + i) * 900, *m] for i, m in enumerate(moves)]
        on = {(first - 1 + s) * 900 for s in signals}
        monkeypatch.setattr(mt5test, "setup", lambda style, window: plan if window[-1][0] in on else None)
        monkeypatch.setattr(mt5test, "leave", lambda style, window, side, held: "yes" if held in leaves else "")
        rules = more.pop("rules", defaults.mt5)
        return [(t.opened // 900 - first, t.closed // 900 - first, pytest.approx(t.r, abs=1e-6))
                for t in simulate(style, bars, [], costs, rules, **more)]
    return run


STILL = (100, 100.5, 99.5, 100)


@pytest.mark.parametrize("moves, r", [
    ([(100, 101, 99.5, 101), (101, 102.5, 100, 102)], 2.0),  # the target
    ([(100, 101, 97, 99)], -1.0),  # the stop
    ([(100, 105, 97, 99)], -1.0),  # both within one candle count as the stop
    ([(100, 101, 99.5, 100), (96, 97, 95, 96)], -4.0),  # opened beyond the stop
])
def test_the_backtest_fills_as_the_broker_would(past, moves, r):
    assert past([*moves, STILL]) == [(0, len(moves) - 1, r)]


def test_the_candle_of_a_stop_out_can_start_the_next_trade(past):
    out, up = (100, 101, 98.5, 100), (100, 102.5, 99.5, 102)
    assert past([out, up, STILL], signals=(0, 1)) == [(0, 0, -1.0), (1, 1, 2.0)]
    # A candle on which the bot itself closes a trade is used up.
    assert past([STILL, up, STILL], signals=(0, 1), leaves=(1,)) == [(0, 1, 0.0)]


def test_a_time_limit_is_the_same_in_the_backtest_as_for_real(past):
    assert past([STILL] * 40, leaves=(NITRO.max_bars,)) == [(0, NITRO.max_bars, 0.0)]


def test_every_trade_pays_the_spread_and_the_nights(past):
    # 100 * 0.002 * 1.5 is 0.3 of the stop distance. Candle 0 opens at 07:00.
    assert past([(100, 101, 97, 99), STILL], costs=Costs(0.002)) == [(0, 0, -1.3)]
    a_night = [STILL] * 70 + [(100, 102.5, 99.5, 102), STILL]
    assert past(a_night, costs=Costs(0.0, -0.001, 0.0)) == [(0, 70, 1.9)]
    short = Setup(-1, 1.0, 2.0)
    assert past([STILL] * 70 + [(100, 100.5, 97.5, 98), STILL], plan=short, costs=Costs(0.0, 0.0, 0.002)) == [(0, 70, 2.2)]


def test_the_backtest_skips_what_the_bot_would_skip(past, defaults):
    out = (100, 101, 98.5, 100)
    assert past([STILL, out, STILL], costs=Costs(0.0021)) == []  # the spread: more than a fifth of the stop
    assert past([(100.6, 101, 99, 100), out, STILL]) == []  # the price has run away
    assert past([out, STILL], plan=Setup(1, 1.0, 2.0, "nearly")) == []  # that is for the owner to say
    assert past([out, STILL], when=lambda t: t != 700 * 900) == []
    # Three losses in a row, then a day of rest.
    losing = [out] * 120
    every = tuple(range(120))
    assert [t[0] for t in past(losing, signals=every)] == [0, 1, 2, 2 + 1 + 96, 100, 101]
    tireless = dataclasses.replace(defaults.mt5, cooldown_losses=0)
    assert len(past(losing, signals=every, rules=tireless)) == 119


def test_a_trailing_stop_in_the_backtest(past):
    moves = [(100, 101.5, 99.5, 101.4), (101.4, 101.45, 100.2, 100.3), STILL]
    assert past(moves, plan=Setup(1, 1.0, 0), trail=True) == [(0, 1, 0.375)]  # a quarter of the 1.5 it was ahead
    assert past(moves, plan=Setup(1, 1.0, 0)) == []


def test_a_trade_that_ends_at_about_nothing_is_no_loss_to_rest_after(past):
    plan, costs = Setup(1, 1.0, 0), Costs(0.0005)
    up, back, out = (100, 100.8, 99.5, 100.6), (100.6, 100.7, 99.9, 100.0), (100, 101, 98.5, 100)
    flat, lost = pytest.approx(-0.075), pytest.approx(-1.075)
    # Three quarters of the way ahead, and back to the entry price: four times running, and no rest.
    assert past([up, back] * 4 + [STILL], plan=plan, costs=costs, signals=(0, 2, 4, 6), trail=True) == [
        (0, 1, flat), (2, 3, flat), (4, 5, flat), (6, 7, flat)]
    # Nor is it a win: the losses before it still count.
    assert past([out, out, up, back, out, out, STILL], plan=plan, costs=costs, signals=(0, 1, 2, 4, 5), trail=True) == [
        (0, 0, lost), (1, 1, lost), (2, 3, flat), (4, 4, lost)]
    # Without a stop that follows, the same candles are three losses and a rest.
    assert [t[:2] for t in past([out] * 4 + [STILL], plan=plan, costs=costs, signals=(0, 1, 2, 3))] == [
        (0, 0), (1, 1), (2, 2)]
    # A trade that opens far beyond a stop at its entry price has lost like any other.
    gap, rise = (98.7, 98.8, 98.5, 98.6), (98.6, 100.1, 98.5, 100.0)
    assert past([up, gap, rise] * 4 + [STILL], plan=plan, costs=costs, signals=(0, 3, 6, 9), trail=True) == [
        (0, 1, pytest.approx(-1.375)), (3, 4, pytest.approx(-1.375)), (6, 7, pytest.approx(-1.375))]
    # So has one that ended at its entry price where that costs a tenth of its risk or more.
    dear = [t[:2] for t in past([up, back] * 4 + [STILL], plan=plan, costs=Costs(0.001), signals=(0, 2, 4, 6), trail=True)]
    assert dear == [(0, 1), (2, 3), (4, 5)]
    # And a gain as small as that is no win: the loss after it is the third, and brings the rest.
    held, small, more = (100, 100.2, 99.9, 100.05), (100.05, 100.1, 99.9, 100.0), (100.15, 100.2, 99.9, 100.0)
    assert past([out, out, held, small, out, out, STILL], plan=plan, signals=(0, 1, 2, 4, 5), leaves=(1,)) == [
        (0, 0, -1.0), (1, 1, -1.0), (2, 3, pytest.approx(0.05)), (4, 4, -1.0)]
    assert past([out, out, held, more, out, out, STILL], plan=plan, signals=(0, 1, 2, 4, 5), leaves=(1,)) == [
        (0, 0, -1.0), (1, 1, -1.0), (2, 3, pytest.approx(0.15)), (4, 4, -1.0), (5, 5, -1.0)]


def test_the_backtest_does_not_look_ahead_at_the_longer_candles(monkeypatch, defaults):
    monkeypatch.setattr(mt5test, "setup", lambda style, window: Setup(1, 1.0, 2.0))
    seen = []
    monkeypatch.setattr(mt5test, "longer_trend", lambda closes: seen.append(len(closes)) or 0)
    bars = [[i * 900, 100.0, 101.0, 99.0, 100.0] for i in range(700)]
    simulate(NITRO, bars, [[i * 3600, 0, 0, 0, 1.0] for i in range(400)], Costs(0.0), defaults.mt5)
    # The first signal is the candle that ends at 650 * 900 = 162.5 hours: 162 hours had finished.
    assert seen[0] == 162


def test_the_longer_trend_and_the_record():
    assert longer_trend([1.0] * 100) == 0
    assert longer_trend([float(i) for i in range(300)]) == 1 and longer_trend([float(-i) for i in range(300)]) == -1
    # In the order in which they closed, as trades on several coins overlap.
    made = record([Trade(1, 2, 2.0, False), Trade(7, 8, -1.0, False), Trade(3, 4, -1.0, True), Trade(5, 6, 3.0, True)], 5)
    assert made == Record(4, 2, 3.0, 2.0, -1.0)


def test_the_movers_of_the_past_are_picked_as_the_bot_picks_them(rig):
    hours = 60
    closes = {"BTCUSD": lambda i: 100 + 0.1 * i, "ETHUSD": lambda i: 100 - i if i < 40 else 60.0,
              "SOLUSD": lambda i: 100.0, "XRPUSD": lambda i: 100 + 2.0 * max(0, i - 30)}
    hourly = {name: [[i * 3600, 0, 0, 0, close(i)] for i in range(hours)] for name, close in closes.items()}
    picks = timetable(hourly, 2)
    assert min(picks) == 28 * 3600  # a day of finished candles, on a four-hour mark
    rig.cfg = rig.bot.m = dataclasses.replace(rig.bot.m, movers=2)
    for hour in (28, 32, 48, 60):
        rig.terminal.bars = lambda s, tf, n: hourly[s][hour - n:hour]
        rig.bot.names = {want: types.SimpleNamespace(name=want) for want in closes}
        rig.bot.movers_at = 0.0
        rig.bot._pick_movers()
        assert rig.bot.movers == picks[hour * 3600], hour
    assert picks[28 * 3600] != picks[60 * 3600]


# The study and its file ---------------------------------------------------------------


def history(terminal, n=None):
    """Give a stand-in terminal a flat past for every symbol."""
    def bars(symbol, timeframe, count):
        have = min(count, (n or {}).get((symbol, timeframe), count))
        step = mt5test.SECONDS[timeframe]
        end = 40_000 * 3600 // step
        return [[i * step, 100.0, 101.0, 99.0, 100.0] for i in range(end - have, end)]
    terminal.bars = bars


def test_the_study_covers_every_style_and_is_read_back(rig, tmp_path, monkeypatch):
    monkeypatch.setattr(mt5test, "COUNTS", {"15m": 4000, "1h": 4000, "4h": 4000, "1d": 700, "1w": 700})
    monkeypatch.setattr(mt5test, "setup", lambda style, window: None)
    rig.terminal.names = [GOLD, "BTCUSD", "ETHUSD"]
    history(rig.terminal)
    lines = []
    result = mt5test.study(rig.bot, lines.append)
    assert set(result["lessons"]) == {
        *(f"{style}:{place}" for style in ("nitro", "moderate", "sniper") for place in (GOLD, MOVERS)),
        f"ema:{GOLD}", "ema:BTCUSD", f"swing:{GOLD}", "swing:BTCUSD",
    } and result["missing"] == {}
    assert any(line.startswith(f"nitro on {GOLD}: unknown. 0 trades") for line in lines)
    study = book(tmp_path)
    assert not study.load() and study.due("Broker-Demo")
    study.save(result)
    assert study.load() and not study.load()
    assert study.about("Broker-Demo", "nitro", GOLD).grade == "unknown" and study.about("Other", "nitro", GOLD) is None


def test_a_short_history_is_not_judged(rig, monkeypatch):
    monkeypatch.setattr(mt5test, "COUNTS", {"15m": 8000, "1h": 8000, "4h": 4000, "1d": 700, "1w": 700})
    monkeypatch.setattr(mt5test, "setup", lambda style, window: None)
    rig.terminal.names = [GOLD, "BTCUSD", "ETHUSD"]
    rig.terminal.most_bars = lambda: 5000
    history(rig.terminal, {(GOLD, "15m"): 1300, (GOLD, "1d"): 0, ("ETHUSD", "15m"): 0})
    result = mt5test.study(rig.bot, lambda line: None)
    assert f"nitro:{GOLD}" not in result["lessons"] and f"sniper:{GOLD}" not in result["lessons"]
    assert result["missing"][f"nitro:{GOLD}"].startswith("MetaTrader gave 650 of 7,350 candles. In MetaTrader, under Tools")
    assert "nitro:ETHUSD" in result["missing"] and f"nitro:{MOVERS}" in result["lessons"]  # BTC alone will do
    assert f"moderate:{GOLD}" in result["lessons"]
    # Where it is the longer candles that are too few, that is what is said.
    assert result["missing"][f"sniper:{GOLD}"].startswith("MetaTrader gave 0 of the 300 1d candles that show the longer trend. In MetaTrader, under")
    history(rig.terminal, {(GOLD, "1w"): 214, ("BTCUSD", "1d"): 100})
    result = mt5test.study(rig.bot, lambda line: None)
    assert result["missing"][f"swing:{GOLD}"].startswith("MetaTrader gave 214 of the 300 1w candles that show the longer trend")
    assert result["missing"]["swing:BTCUSD"].startswith("MetaTrader gave 0 of 50 candles") and f"sniper:{GOLD}" in result["lessons"]


def test_a_study_that_changes_brokers_half_way_is_thrown_away(rig, monkeypatch):
    monkeypatch.setattr(mt5test, "COUNTS", {"15m": 10, "1h": 10, "4h": 10, "1d": 10, "1w": 10})
    history(rig.terminal)

    def costs(symbol):
        rig.terminal.server = "Other-Live"
        return Costs(0.001)

    rig.terminal.costs = costs
    with pytest.raises(Mt5Error, match="another broker"):
        mt5test.study(rig.bot, lambda line: None)


def test_candles_are_waited_for(monkeypatch):
    monkeypatch.setattr(mt5test, "COUNTS", {"15m": 100, "1h": 100})
    asked = []

    class Slow:
        connected = True
        answers = {("A", "15m"): [None, None, 10, 10, 60, 100], ("B", "15m"): [40], ("B", "1h"): [None]}

        def account(self):
            self.connected = True

        def watch(self, symbol):
            pass

        def bars(self, symbol, timeframe, count):
            asked.append(count)
            left = self.answers[symbol, timeframe]
            n = left.pop(0) if len(left) > 1 else left[0]
            if n is None or not self.connected:
                self.connected = False
                raise Mt5Error("not ready")
            return [0] * n

    looks = []
    monkeypatch.setattr(mt5test.time, "sleep", lambda s: looks.append(s))
    found = mt5test.fetch(Slow(), [("A", "15m"), ("B", "15m"), ("B", "1h")], 100_000)
    assert {key: len(bars) for key, bars in found.items()} == {("A", "15m"): 100, ("B", "15m"): 40, ("B", "1h"): 0}
    assert set(asked) == {100}  # never less because of a fault
    assert len(looks) >= mt5test.QUIET  # a short answer is only believed after a minute
    asked.clear()
    assert mt5test.fetch(Slow(), [("B", "15m")], 40)["B", "15m"] == [0] * 40
    assert asked == [40]  # MetaTrader refuses to give more than its own limit


def test_a_failed_part_keeps_its_earlier_lesson(rig, tmp_path, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(mt5test.time, "time", lambda: now[0])
    study = rig.bot.study = book(tmp_path)
    study.save(raw((f"nitro:{GOLD}", lesson(BAD)), ("ema:BTCUSD", lesson(FLAT)), ("nitro:GONE", lesson(GOOD)), at=now[0]))
    study.save(raw((f"nitro:{GOLD}", lesson(GOOD)), server="Other", at=now[0]))  # another broker's are kept apart
    failed = {key: "MetaTrader gave 0 of 5 candles" for key in (f"nitro:{GOLD}", f"sniper:{GOLD}")}
    study.save(raw(("ema:BTCUSD", lesson(GOOD)), missing=failed, at=now[0]))
    assert study.load()
    known = study.known["Broker-Demo"]
    assert known.lessons == {f"nitro:{GOLD}": lesson(BAD), "ema:BTCUSD": lesson(GOOD)}
    assert study.about("Other", "nitro", GOLD) == lesson(GOOD)
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.tick()
    assert rig.opened() == []  # still held back
    said = rig.bot.command("/lessons")
    assert f"nitro on {GOLD}: -40R in 200 trades (from an earlier test)" in said
    assert f"nitro on {GOLD}, sniper on {GOLD}: MetaTrader gave 0 of 5 candles" in said and "tries again tomorrow" in said
    now[0] += DAY - 60
    assert not study.due("Broker-Demo")
    now[0] += 120
    assert study.due("Broker-Demo") and not study.due("Other")  # that one was complete: once a week
    now[0] += 6 * DAY
    assert study.due("Other")


def test_lessons_are_saved_although_a_virus_scanner_holds_the_file(tmp_path, monkeypatch):
    study, replace, tries = book(tmp_path), mt5test.os.replace, []

    def busy(old, new):
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError(5, "Access is denied")
        replace(old, new)

    monkeypatch.setattr(mt5test.os, "replace", busy)
    study.save(raw((f"nitro:{GOLD}", lesson(GOOD))))
    assert study.load() and len(tries) == 3


def test_a_broken_file_of_lessons_does_not_stop_the_bot(rig, tmp_path, caplog):
    study = book(tmp_path)
    study.save(raw((f"nitro:{GOLD}", lesson(BAD))))
    assert study.load()
    for text in ("{", '{"version": %d, "servers": {"Broker-Demo": {}}}' % mt5test.VERSION):
        study.path.write_text(text)
        study.stamp = 1.0
        assert not study.load() and not study.load() and study.about("Broker-Demo", "nitro", GOLD)  # keeps what it knew
        study.save(raw((f"nitro:{GOLD}", lesson(GOOD))))  # the next backtest replaces it
        assert study.load() and study.about("Broker-Demo", "nitro", GOLD) == lesson(GOOD)
    assert caplog.text.count("Could not read lessons.json") == 2  # not in every round
    study.path.write_text('{"version": 1, "server": "Broker-Demo", "lessons": {}}')
    study.stamp = 1.0
    assert study.load() and study.due("Broker-Demo")  # made by other rules
    # So was what the version before this one found: its backtest followed a stop in another way.
    study.save(raw((f"nitro:{GOLD}", lesson(GOOD))))
    assert study.load() and not study.due("Broker-Demo")
    study.path.write_text(json.dumps(json.loads(study.path.read_text()) | {"version": 3}))
    study.stamp = 1.0
    assert study.load() and study.due("Broker-Demo") and study.about("Broker-Demo", "nitro", GOLD) is None


def test_a_broker_without_lessons_is_tested_at_once_and_trades_only_with_a_yes(rig, tmp_path):
    study = rig.bot.study = book(tmp_path)
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    rig.tick()
    first = study.process
    assert first is not None and rig.opened() == []
    assert any("has not tested the styles on the prices of Broker-Demo yet" in s and "asks you before each trade" in s for s in rig.said)
    assert "NITRO asks" in rig.said[-1] and f"Bear: not tested on {GOLD}" in rig.said[-1]
    first.wait()
    study.save(raw((f"nitro:{GOLD}", lesson(GOOD))))
    rig.tick()
    rig.tick()
    said = [s for s in rig.said if s.startswith("The backtest is done.")]
    assert len(said) == 1 and f"Made money:\n  nitro on {GOLD}: +40R in 200 trades" in said[0]
    assert len(rig.opened()) == 1 and study.process is None
    rig.terminal.open_positions.clear()
    rig.terminal.login, rig.terminal.server = 9, "Other-Live"  # the same day
    rig.tick()
    assert study.process is not None and len(rig.opened()) == 1 and "Bear: not tested" in rig.said[-1]
    study.process.wait()
    # A result for the broker that was left says nothing about this one.
    rig.bot.command("/backtest")
    study.process.wait()
    study.save(raw((f"nitro:{GOLD}", lesson(BAD))))
    study.stamp = 1.0
    rig.tick()
    assert sum(s.startswith("The backtest is done.") for s in rig.said) == 1
    study.save(raw((f"nitro:{GOLD}", lesson(BAD)), server="Other-Live"))
    study.stamp = 1.0
    rig.tick()
    assert sum(s.startswith("The backtest is done.") for s in rig.said) == 2


def test_a_backtest_that_fails_is_tried_again_without_a_flood_of_messages(rig, tmp_path, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(mt5test.time, "time", lambda: now[0])
    study = rig.bot.study = book(tmp_path, "raise SystemExit(1)")
    for _ in range(3):
        rig.tick()
        study.process.wait()
        rig.tick()
        assert study.process is None and not study.due("Broker-Demo")
        now[0] += 3700
    assert sum("backtest did not finish" in s for s in rig.said) == 1
    assert sum("has not tested the styles on the prices" in s for s in rig.said) == 1
    # The owner is told how it ended also when a test was running already.
    study.start("Broker-Demo")
    assert "already running" in rig.bot.command("/backtest")
    study.process.wait()
    rig.tick()
    assert sum("backtest did not finish" in s for s in rig.said) == 2
    study.command = [str(tmp_path / "no-such-program")]
    rig.telegram.forget("study")
    now[0] += 3700
    rig.tick()
    assert "could not be started" in rig.said[-1] and rig.bot.command("/backtest") == "It could not be started."


def test_a_repeated_backtest_only_speaks_up_when_something_changed(rig, tmp_path):
    study = rig.bot.study = book(tmp_path)

    def rerun(one):
        study.start("Broker-Demo")
        study.process.wait()
        study.save(raw((f"nitro:{GOLD}", one)))
        study.stamp = 1.0
        rig.tick()
        return sum(s.startswith("The backtest is done.") for s in rig.said)

    assert [rerun(lesson(GOOD)), rerun(lesson(GOOD)), rerun(lesson(BAD))] == [1, 1, 2]
    assert "running in the background" in rig.bot.command("/backtest")
    assert "already running" in rig.bot.command("/backtest") or study.process.poll() is not None
    assert rerun(lesson(BAD)) == 3  # the owner asked


def test_the_backtest_command_saves_what_it_could_test(defaults, tmp_path, monkeypatch, capsys):
    study = book(tmp_path)
    study.save(raw((f"nitro:{GOLD}", lesson(BAD))))
    monkeypatch.setattr(cli, "mt5_study", lambda: study)
    monkeypatch.setattr("bot.terminal.Terminal", FakeTerminal)
    outcome = raw(("ema:BTCUSD", lesson(GOOD)), missing={f"nitro:{GOLD}": "no candles"})
    monkeypatch.setattr(mt5test, "study", lambda bot, say: outcome)
    cli.cmd_mt5_backtest(defaults, None)
    assert f"nitro on {GOLD}: not tested, no candles" in capsys.readouterr().out
    assert study.load() and set(study.known["Broker-Demo"].lessons) == {f"nitro:{GOLD}", "ema:BTCUSD"}
    outcome["lessons"] = {}
    with pytest.raises(cli.config.ConfigError, match="Nothing could be tested"):
        cli.cmd_mt5_backtest(defaults, None)
    assert not study.load()  # left as it was


# What MetaTrader itself is asked ------------------------------------------------------


def deal(position, entry, profit=0.0, volume=1.0, kind=0, when=100, magic=5, reason=3):
    return types.SimpleNamespace(position_id=position, entry=entry, profit=profit, swap=-1.0, commission=0.0, fee=0.0,
                                 volume=volume, type=kind, time=when, magic=magic, symbol=GOLD, reason=reason)


@pytest.fixture
def metatrader(monkeypatch):
    fake = types.SimpleNamespace(
        DEAL_ENTRY_IN=0, DEAL_TYPE_BUY=0, DEAL_REASON_SL=4, DEAL_REASON_TP=5, DEAL_REASON_SO=6, TRADE_ACTION_SLTP=6,
        TRADE_ACTION_DEAL=1, ORDER_TIME_GTC=0, ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1, COPY_TICKS_INFO=1,
        SYMBOL_SWAP_MODE_DISABLED=0, SYMBOL_SWAP_MODE_POINTS=1, SYMBOL_SWAP_MODE_CURRENCY_SYMBOL=2,
        SYMBOL_SWAP_MODE_CURRENCY_MARGIN=3, SYMBOL_SWAP_MODE_CURRENCY_DEPOSIT=4, SYMBOL_SWAP_MODE_INTEREST_CURRENT=5,
        SYMBOL_SWAP_MODE_INTEREST_OPEN=6, SYMBOL_SWAP_MODE_REOPEN_CURRENT=7, SYMBOL_SWAP_MODE_REOPEN_BID=8,
        last_error=lambda: (-1, "failed"),
    )
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake)
    return fake


def test_the_terminal_reads_history_and_moves_stops(metatrader):
    asked = []
    metatrader.history_deals_get = lambda a=None, b=None, position=None: [
        deal(1, 0, when=10), deal(1, 1, -20.0, 0.4, 1, 20, 0), deal(1, 1, 5.0, 0.6, 1, 30, 0, reason=6),
        *([] if position else [deal(2, 0, kind=1), deal(3, 1, 9.0), deal(0, 0, 1000.0)]),  # still open, cut off, a deposit
    ]
    metatrader.order_send = lambda request: asked.append(request) or types.SimpleNamespace(
        retcode=10010, comment="in part", volume=0.6, order=8)
    metatrader.terminal_info = lambda: types.SimpleNamespace(maxbars=5000)
    terminal = Terminal()
    assert terminal.history(10) == [Closed(1, GOLD, 1, 5, -18.0, 30)]
    assert terminal.outcome(1) == (-18.0, "closed by the broker, the margin ran out")
    assert terminal.most_bars() == 5000
    pos = types.SimpleNamespace(symbol=GOLD, ticket=7, tp=110.0, magic=5, volume=1.0, side=1)
    assert terminal.move_stop(pos, 101.0).code == 10010
    assert asked == [{"action": 6, "symbol": GOLD, "position": 7, "sl": 101.0, "tp": 110.0, "magic": 5}]
    assert terminal.shut(pos, 100.0, 1) == Answer(10010, "in part", 0.6, 8)


def test_the_running_candle_is_read_as_far_as_it_has_come(metatrader):
    asked = []
    metatrader.copy_rates_from_pos = lambda *a: asked.append(a) or [(900, 1.0, 3.0, 0.5, 2.0, 9, 3, 0)]
    assert Terminal().forming(GOLD, "15m") == [900, 1.0, 3.0, 0.5, 2.0] and asked == [(GOLD, 15, 0, 1)]
    for nothing in (None, []):
        metatrader.copy_rates_from_pos = lambda *a: nothing
        assert Terminal().forming(GOLD, "15m") is None


def test_the_spread_comes_from_ticks_and_not_from_the_candles(metatrader, monkeypatch):
    hours = [(i * 3600, 1, 1, 1, 2000.0, 9, 3, 0) for i in range(24)]  # 3 points is their lowest spread
    minutes = [(i * 60, 1, 1, 1, 2000.0, 9, s, 0) for i, s in enumerate((20, 30, 40))]
    info = types.SimpleNamespace(point=0.01, swap_mode=1, swap_long=-50.0, swap_short=20.0)
    metatrader.copy_rates_from_pos = lambda s, tf, start, count: minutes if tf == 1 else hours
    metatrader.symbol_info = lambda s: info
    metatrader.symbol_info_tick = lambda s: types.SimpleNamespace(bid=2000.0, ask=2000.5)
    slow = []

    def ticks(symbol, since, count, flags):
        slow.append(since)
        if len(slow) < 3:
            return None  # MetaTrader is still loading them
        wide = 5.0 if since == 0 else 0.8  # one hour with a spike
        return [(since + 1, 2000.0, 2000.0 + wide), (since + 2, 0.0, 0.0), (since + 7200, 2000.0, 2999.0)]

    metatrader.copy_ticks_from = ticks
    monkeypatch.setattr("bot.terminal.time.sleep", lambda s: None)
    costs = Terminal().costs(GOLD)
    assert (costs.spread, costs.long, costs.short) == (
        pytest.approx(0.8 / 2000), pytest.approx(-0.5 / 2000), pytest.approx(0.2 / 2000))
    assert slow[:4] == [0, 0, 0, 3600]
    info.swap_mode, info.swap_long = 5, -18.0  # percent a year
    metatrader.copy_ticks_from = lambda *a: None  # no ticks to be had
    monkeypatch.setattr("bot.terminal.TICK_SECONDS", 0)
    costs = Terminal().costs(GOLD)
    assert (costs.spread, costs.long) == (pytest.approx(0.3 / 2000), pytest.approx(-0.0005))
    minutes.clear()
    info.swap_mode = 0
    assert Terminal().costs(GOLD) == Costs(pytest.approx(0.5 / 2000), 0.0, 0.0)
    hours.clear()
    with pytest.raises(Mt5Error, match="costs of"):
        Terminal().costs(GOLD)


def test_an_empty_list_of_symbols_is_a_fault_and_not_a_broker_without_any(metatrader):
    metatrader.symbols_get = lambda: ()
    with pytest.raises(Mt5Error, match="list of symbols"):
        Terminal().symbols()


@pytest.mark.parametrize("mode, figure", [
    (1, -10.0), (7, -10.0), (8, -10.0),  # points of 0.1, at a price of 2000
    (5, -18.0), (6, -18.0),  # percent a year
    (2, -0.05), (3, -100.0), (4, -80.0),  # money for a lot of 100 ounces: in gold, in dollars, in pounds
])
def test_financing_is_understood_however_the_broker_gives_it(metatrader, mode, figure):
    metatrader.copy_rates_from_pos = lambda s, tf, start, count: [(i * 3600, 1, 1, 1, 2000.0, 9, 3, 0) for i in range(24)]
    metatrader.copy_ticks_from = lambda s, since, count, flags: [(since, 2000.0, 2000.4)]
    metatrader.symbol_info = lambda s: types.SimpleNamespace(
        point=0.1, swap_mode=mode, swap_long=figure, swap_short=0.0, trade_contract_size=100.0,
        currency_base="XAU", currency_profit="USD", currency_margin="USD")
    metatrader.order_calc_profit = lambda kind, symbol, volume, a, b: (b - a) * volume * 100 * 0.8
    assert Terminal().costs(GOLD) == Costs(pytest.approx(0.0002), pytest.approx(-0.0005), 0.0)


def test_moderate_has_no_time_limit():
    assert MODERATE.max_bars == 0 and styles.EMA.max_bars == 0  # what simulate() keys its cache on
