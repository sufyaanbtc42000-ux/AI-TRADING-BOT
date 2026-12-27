"""The backtest on the broker's prices, what is learnt from it, and the argument about trades."""

import json
import sys
import types

import pytest
from test_mt5 import GOLD, FakeTerminal, Rig  # noqa: F401

from bot import mt5 as mt5_module, mt5test, styles
from bot.judge import Lesson, debate
from bot.mt5test import Record, Study, Trade, longer_trend, record, simulate, trailed
from bot.styles import NITRO, Setup
from bot.telegram import Message, Telegram
from bot.terminal import Closed, Mt5Error, Terminal

GOOD, BAD = Record(200, 60, 40.0, 15.0, -10.0), Record(200, 60, -40.0, -15.0, -50.0)
FEW, FLAT = Record(5, 3, 4.0, 2.0, -1.0), Record(200, 60, 2.0, 1.0, -20.0)


@pytest.fixture
def rig(defaults, monkeypatch):
    return Rig(defaults, monkeypatch)


def lesson(all_=GOOD, against=FEW, trail=BAD):
    return Lesson(all_, against, trail)


def teach(rig, **lessons):
    class Known:
        stamp, tried, process, running, server, at = 1.0, 0.0, None, False, "Broker-Demo", 0.0
        load = failed = staticmethod(lambda: False)
        due = staticmethod(lambda server: False)

        def about(self, server, style, symbol):
            return self.lessons.get(f"{style}:{symbol}")

    rig.bot.study = Known()
    rig.bot.study.lessons = {f"{style}:{GOLD}": found for style, found in lessons.items()}
    rig.bot.store.set(**{"off:crypto": "1"})


# The argument ------------------------------------------------------------------


def test_the_judge_weighs_the_evidence():
    def ruling(found, trend=0, live=None):
        return debate(found, 1, trend, live).ruling

    assert ruling(None) == "take"  # nothing learnt yet: the style's own rules decide
    assert ruling(lesson(GOOD)) == ruling(lesson(GOOD), -1) == "take"
    assert ruling(lesson(BAD)) == ruling(lesson(BAD), 1) == ruling(lesson(BAD), 1, (5, 5, 90.0)) == "leave"
    assert ruling(lesson(BAD), 1, (12, 8, 90.0)) == "ask"  # it does well for real
    assert ruling(lesson(GOOD, against=BAD), -1) == "ask"
    assert ruling(lesson(FLAT, against=BAD), -1) == "leave"
    assert ruling(lesson(FLAT)) == ruling(lesson(FEW)) == "take" and ruling(lesson(FEW), -1) == "ask"
    assert ruling(None, 0, (12, 2, -90.0)) == "ask" and ruling(None, 0, (9, 0, -90.0)) == "take"
    assert Lesson(Record(200, 60, 40.0, -1.0, -10.0), FEW, FEW).grade == "unproven"  # it stopped working


def test_a_style_that_lost_money_in_the_backtest_is_left_alone(rig):
    teach(rig, nitro=lesson(BAD), ema=lesson(GOOD))
    rig.plans = {"nitro": Setup(1, 2.0, 4.0), "ema": Setup(1, 2.0, 0)}
    rig.tick()
    rig.tick()
    assert [s[6] for s in rig.opened()] == [mt5_module.MAGIC + 4]
    left = [s for s in rig.said if "the judge left it" in s]
    assert len(left) == 1 and "Bear: lost money in the backtest here (200 trades" in left[0]
    took = next(s for s in rig.said if "EMA took a trade" in s)
    assert "Bull: made money in the backtest here" in took
    assert "Judge: leave it" in rig.bot.command("/why") and "Judge: take it" in rig.bot.command("/why")
    rig.bot.command("/off judge")
    rig.tick()
    assert mt5_module.MAGIC + 1 in [s[6] for s in rig.opened()]


def test_a_close_argument_is_put_to_the_owner_with_buttons(rig):
    teach(rig, nitro=lesson(GOOD, against=BAD))
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}
    whole = rig.terminal.bars
    rig.terminal.bars = lambda s, tf, n: (
        [[i, 0, 0, 0, 200.0 - i * 0.1] for i in range(n)] if n == mt5test.HIGHER_BARS else whole(s, tf, n)
    )
    rig.tick()
    asked = rig.said[-1]
    assert rig.opened() == [] and "the bear has the better argument" in asked and "has lost money here" in asked
    assert asked.buttons == [[("Take it", "yes 1"), ("Leave it", "no 1")]]
    rig.updates.append({"update_id": 1, "callback_query": {"id": "9", "data": "yes 1", "message": {"chat": {"id": 42}}}})
    rig.tick(new_candle=False)
    assert len(rig.opened()) == 1
    rig.updates.append({"update_id": 2, "callback_query": {"id": "9", "data": "pause", "message": {"chat": {"id": 7}}}})
    rig.tick(new_candle=False)
    assert rig.bot.store.get("halted") == ""  # pressed in another chat


def test_question_numbers_go_on_after_a_restart(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0, "nearly")}
    rig.tick()
    again = mt5_module.Mt5Bot(rig.cfg, rig.bot.store, rig.terminal, rig.telegram)
    assert again.asked == 1 and "no open question" in again.command("/yes 1")


# Trailing and resting ------------------------------------------------------------


def test_the_trailing_stop_only_ever_comes_nearer():
    assert trailed(1, 100, 2, 101.9, 98) == 98
    assert trailed(1, 100, 2, 102, 98) == 100 and trailed(1, 100, 2, 107, 100) == 105
    assert trailed(1, 100, 2, 103, 105) == 105
    assert trailed(-1, 100, 2, 97, 102) == 99 and trailed(-1, 100, 2, 99, 102) == 102


def test_the_stop_follows_only_where_the_backtest_favours_it(rig):
    better = Record(210, 90, 60.0, 30.0, -8.0)
    for trail, moved in ((BAD, False), (better, True)):
        rig.terminal.open_positions.clear()
        teach(rig, nitro=lesson(GOOD, trail=trail))
        rig.plans = {"nitro": Setup(1, 2.0, 0)}
        rig.tick()
        pos = rig.terminal.open_positions[0]
        rig.terminal.open_positions[0] = pos = mt5_module.dataclasses.replace(pos, time=900)
        rig.bars = rig.terminal.bars = lambda s, tf, n: [[rig.candle * 900, 100, 105.0, 99, 104.0]]
        rig.terminal.price[GOLD] = (104.0, 104.1)
        rig.tick()
        assert rig.terminal.open_positions[0].sl == (103.0 if moved else pos.sl)
        rig.terminal.price[GOLD] = (100.0, 100.1)
        rig.bars = rig.terminal.bars = lambda s, tf, n: [[rig.candle, 100, 101, 99, 100.0]]
    assert any("NITRO moved the stop-loss" in s for s in rig.said)
    rig.bars = rig.terminal.bars = lambda s, tf, n: [[rig.candle * 900, 100, 110.0, 99, 104.0]]
    rig.terminal.price[GOLD] = (104.0, 104.1)  # it already fell back below where the stop belongs
    rig.tick()
    assert rig.terminal.sent[-1][0] == "close"


def test_a_style_rests_after_three_losses_in_a_row(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0)}

    def lose(profit=-20.0):
        rig.tick()
        pos = rig.terminal.open_positions.pop()
        rig.terminal.outcomes[pos.ticket] = (profit, "stop-loss")
        rig.tick(new_candle=False)

    for profit in (-20.0, -20.0, 40.0, -20.0, -20.0):
        lose(profit)
    assert not any("rests there" in s for s in rig.said)
    lose()
    assert sum("NITRO lost 3 times in a row" in s for s in rig.said) == 1
    rig.tick()
    assert len(rig.opened()) == 6 and "resting after losses" in rig.bot.status()
    rig.bot.command("/on nitro")
    rig.tick()
    assert len(rig.opened()) == 7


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
    assert "Total: +35.00 USD from 3 trades" in said and f"BTCUSD +50.00, {GOLD} -15.00" in said
    assert "2024-10-04: -20.00 USD, 0 of 1 won\n2024-10-05: +55.00 USD, 2 of 2 won" in rig.bot.command("/daily")
    assert rig.bot.command("/trades").count("\n") == 3
    assert rig.bot.command("/menu").buttons and rig.bot.command("/switches").buttons[0][0] == ("nitro: on", "off nitro")


def test_a_trade_can_be_closed_from_the_phone(rig):
    rig.bot.store.set(**{"off:crypto": "1"})
    rig.plans = {"nitro": Setup(1, 2.0, 4.0), "sniper": Setup(1, 2.0, 4.0)}
    rig.tick()
    first = rig.terminal.open_positions[0].ticket
    assert rig.bot.command("/close").buttons[0][0][1] == f"close {first}"
    assert "no such trade" in rig.bot.command("/close 999") and len(rig.terminal.open_positions) == 2
    assert "closed" in rig.bot.command(f"/close {first}") and len(rig.terminal.open_positions) == 1
    assert "closed" in rig.bot.command("/close all") and rig.terminal.open_positions == []
    assert "no open trade" in rig.bot.command("/close all")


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
    assert reports == ["Daily report for 2026-12-28: 1 trades closed, 0 won, -20.00 USD.\n"
                       "Equity 9,980.00 USD (-20.00 USD since that day began)."]


def test_buttons_reach_telegram():
    telegram, sent = Telegram("t", "42", "[MT5] "), []
    telegram.call = lambda method, **params: sent.append(params) or {"ok": True}
    telegram.send(Message("Well?", [[("Yes", "yes 1")]]))
    telegram.send("plain")
    telegram.flush()
    assert sent[0]["text"] == "[MT5] Well?" and "reply_markup" not in sent[1]
    assert sent[0]["reply_markup"] == {"inline_keyboard": [[{"text": "Yes", "callback_data": "yes 1"}]]}


# The backtest ------------------------------------------------------------------------


def candles(moves, n=700):
    """Flat candles, then the given (open, high, low, close)."""
    bars = [[i * 900, 100.0, 101.0, 99.0, 100.0] for i in range(n)]
    return bars + [[(n + i) * 900, *m] for i, m in enumerate(moves)]


@pytest.mark.parametrize("moves, r", [
    ([(100, 101, 99.5, 101), (101, 102.5, 100, 102)], 2.0),  # the target
    ([(100, 101, 97, 99)], -1.0),  # the stop
    ([(100, 105, 97, 99)], -1.0),  # both within one candle count as the stop
    ([(100, 101, 99.5, 100), (96, 97, 95, 96)], -4.0),  # opened beyond the stop
])
def test_the_backtest_fills_as_the_broker_would(monkeypatch, moves, r):
    signal = 699 * 900
    monkeypatch.setattr(mt5test, "setup", lambda style, window: Setup(1, 1.0, 2.0) if window[-1][0] == signal else None)
    monkeypatch.setattr(mt5test, "leave", lambda *a: "")
    done = simulate(NITRO, candles([*moves, (100, 100, 100, 100)]), [], 0.001)
    assert len(done) == 1 and done[0].opened == 700 * 900
    assert done[0].r == pytest.approx(r - 0.1)  # less the cost


def test_the_backtest_does_not_look_ahead_at_the_longer_candles(monkeypatch):
    monkeypatch.setattr(mt5test, "setup", lambda style, window: Setup(1, 1.0, 2.0))
    seen = []
    monkeypatch.setattr(mt5test, "longer_trend", lambda closes: seen.append(len(closes)) or 0)
    simulate(NITRO, candles([]), [[i * 3600, 0, 0, 0, 1.0] for i in range(400)], 0.0)
    # The first signal is the candle that ends at 650 * 900 = 162.5 hours: 162 hours had finished.
    assert seen[0] == 162


def test_the_longer_trend_and_the_record():
    assert longer_trend([1.0] * 100) == 0
    assert longer_trend([float(i) for i in range(300)]) == 1 and longer_trend([float(-i) for i in range(300)]) == -1
    made = record([Trade(1, 2, 2.0, False), Trade(3, 4, -1.0, True), Trade(5, 6, -1.0, True), Trade(7, 8, 3.0, False)], 5)
    assert made == Record(4, 2, 3.0, 2.0, -2.0)


def test_the_study_covers_every_style_and_is_read_back(rig, tmp_path, monkeypatch):
    monkeypatch.setattr(mt5test, "PAUSE", 0)
    rig.terminal.names = [GOLD, "BTCUSD", "ETHUSD"]
    rig.terminal.bars = lambda s, tf, n: [[i * mt5test.SECONDS[tf], 100.0, 101.0, 99.0, 100.0] for i in range(3600)]
    result = mt5test.study(rig.bot, lambda line: None)
    assert set(result["lessons"]) == {
        f"{style}:{s}" for style in styles.STYLES for s in rig.terminal.names if style != "ema" or s != "ETHUSD"
    }
    book = Study(tmp_path / "data" / "lessons.json", [sys.executable, "-c", "raise SystemExit(1)"])
    assert not book.load() and book.due("Broker-Demo")
    book.save(result)
    assert book.load() and not book.load()
    assert book.about("Broker-Demo", "nitro", GOLD).grade == "unknown" and book.about("Other", "nitro", GOLD) is None
    assert not book.due("Broker-Demo") and book.due("Other")
    book.start()
    book.process.wait()
    assert not book.due("Other") and book.failed() and not book.failed()  # tried today; said once
    book.path.write_text("{")
    assert not book.load() and book.about("Broker-Demo", "nitro", GOLD)  # keeps what it knew


def test_a_finished_backtest_is_announced(rig, tmp_path):
    book = Study(tmp_path / "data" / "lessons.json", [sys.executable, "-c", "pass"])
    rig.bot.study = book
    rig.tick()
    assert book.process is not None  # started by itself: nothing was known
    book.process.wait()
    one = {"trades": 200, "wins": 60, "total": 40.0, "late": 9.0, "worst": -5.0}
    book.save({"version": mt5test.VERSION, "server": "Broker-Demo", "at": mt5test.time.time(),
               "lessons": {f"ema:{GOLD}": {"all": one, "against": one, "trail": one}}})
    rig.tick()
    rig.tick()
    said = [s for s in rig.said if s.startswith("The backtest is done.")]
    assert len(said) == 1 and f"Made money:\n  ema {GOLD}: +40R in 200 trades" in said[0]


def test_history_waits_and_asks_for_less(monkeypatch):
    monkeypatch.setattr(mt5test, "PAUSE", 0)
    sizes = iter([300, 900, 900])

    class Slow:
        def bars(self, symbol, timeframe, count):
            if count > 10000:
                raise Mt5Error("too many")
            return [0] * next(sizes)

    assert len(mt5test.history(Slow(), GOLD, "15m")) == 900


# What MetaTrader itself is asked ------------------------------------------------------


def deal(position, entry, profit=0.0, volume=1.0, kind=0, when=100, magic=5):
    return types.SimpleNamespace(position_id=position, entry=entry, profit=profit, swap=-1.0, commission=0.0, fee=0.0,
                                 volume=volume, type=kind, time=when, magic=magic, symbol=GOLD)


def test_the_terminal_reads_history_spread_and_moves_stops(monkeypatch):
    asked = []
    fake = types.SimpleNamespace(
        DEAL_ENTRY_IN=0, DEAL_TYPE_BUY=0, TRADE_ACTION_SLTP=6,
        history_deals_get=lambda a, b: [
            deal(1, 0, when=10), deal(1, 1, -20.0, 0.4, 1, 20, 0), deal(1, 1, 5.0, 0.6, 1, 30, 0),
            deal(2, 0, kind=1), deal(3, 1, 9.0), deal(0, 0, 1000.0),  # still open, cut off, a deposit
        ],
        copy_rates_from_pos=lambda *a: [(0, 1, 1, 1, 2000.0, 9, s, 0) for s in (20, 30, 40)],
        symbol_info=lambda s: types.SimpleNamespace(point=0.01),
        order_send=lambda request: asked.append(request) or types.SimpleNamespace(retcode=10009, comment="done"),
    )
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake)
    terminal = Terminal()
    assert terminal.history(10) == [Closed(1, GOLD, 1, 5, -18.0, 30)]
    assert terminal.spread(GOLD, "1h") == pytest.approx(0.3 / 2000)
    pos = types.SimpleNamespace(symbol=GOLD, ticket=7, tp=110.0, magic=5)
    assert terminal.move_stop(pos, 101.0).code == 10009
    assert asked == [{"action": 6, "symbol": GOLD, "position": 7, "sl": 101.0, "tp": 110.0, "magic": 5}]


def test_lessons_survive_the_json_round_trip():
    assert json.loads(json.dumps(mt5test.asdict(GOOD))) == mt5test.asdict(GOOD)
