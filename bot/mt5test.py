"""Test the MetaTrader 5 styles on past candles: "python -m bot mt5-backtest".

A signal on a finished candle is filled at the next candle's opening price, the stop-loss
and the target are checked against each candle's high and low, and every trade pays the
spread. Financing (swap) is not counted. Results are in R: 1R is what a trade loses at its
first stop-loss."""

import json
import logging
import os
import subprocess
import time
from bisect import bisect_right
from dataclasses import asdict, dataclass
from pathlib import Path

from .strategy import ema
from .styles import STYLES, Style, enough, leave, setup

log = logging.getLogger(__name__)

SECONDS = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
HIGHER = {"15m": "1h", "1h": "4h", "4h": "1d"}  # the longer candles that show each style's trend
HIGHER_BARS = 300
VERSION = 1  # of the saved lessons: raise it when their form or the styles' rules change
SLIPPAGE = 1.5  # what a round trip costs, in spreads
PAUSE = 2.0  # seconds between looks while MetaTrader fetches history
RENEW, RETRY = 7 * 86400, 86400  # how old lessons may get, and the wait after a failed try
MIN_TRADES = 30  # fewer say too little to judge by


def longer_trend(closes: list[float]) -> int:
    """+1 above the 200-candle average of the longer candles, -1 below it, 0 if unknown."""
    if len(closes) < 250:
        return 0
    average = ema(closes[-HIGHER_BARS:], 200)[-1]
    return (closes[-1] > average) - (closes[-1] < average)


def trailed(side: int, entry: float, stop: float, best: float, sl: float) -> float:
    """Where a trailing stop belongs: one stop distance behind the best price, from the
    moment the trade was that far ahead. Never further away than it is."""
    if (best - entry) * side < stop:
        return sl
    level = best - side * stop
    return max(sl, level) if side > 0 else min(sl, level)


@dataclass(frozen=True)
class Trade:
    opened: int
    closed: int
    r: float
    against: bool  # against the longer trend


@dataclass(frozen=True)
class Record:
    trades: int = 0
    wins: int = 0
    total: float = 0.0  # in R
    late: float = 0.0  # of which in the later half of the time tested
    worst: float = 0.0  # the deepest fall from a high, in R

    @property
    def enough(self) -> bool:
        return self.trades >= MIN_TRADES

    def text(self) -> str:
        return f"{self.trades} trades, {self.wins} won, {self.total:+.1f}R, worst run {self.worst:.1f}R"


def simulate(style: Style, bars: list[list[float]], higher: list[list[float]], cost: float,
             trail: bool = False, cache: dict | None = None) -> list[Trade]:
    """`cost` is what a round trip costs as a share of the price. `cache` may be shared by
    runs over the same candles, to save working out every signal again."""
    cache = {} if cache is None else cache
    step, longer = SECONDS[style.timeframe], SECONDS[HIGHER[style.timeframe]]
    ends, closes = [b[0] + longer for b in higher], [b[4] for b in higher]
    done, pos, back = [], None, style.bars - 1

    for i in range(back, len(bars) - 1):
        bar, after = bars[i], bars[i + 1]
        if pos is None:
            if i not in cache:
                window = bars[i - back:i + 1]
                cache[i] = setup(style, window) if enough(style, window) else None
            plan = cache[i]
            if plan and not plan.doubt:
                known = bisect_right(ends, bar[0] + step)  # candles that had finished by then
                trend = longer_trend(closes[max(0, known - HIGHER_BARS):known])
                target = after[1] + plan.side * plan.target if plan.target else None
                pos = (plan.side, after[1], target, i + 1, plan.stop, trend == -plan.side)
                sl = after[1] - plan.side * plan.stop
            continue
        side, entry, tp, at, stop, against = pos
        out = None
        if (bar[1] - sl) * side <= 0:
            out = bar[1]  # it opened beyond the stop: that is the price one gets
        elif (bar[3] - sl if side > 0 else sl - bar[2]) <= 0:
            out = sl
        elif tp is not None and (bar[2] - tp if side > 0 else tp - bar[3]) >= 0:
            out = tp
        else:
            key = (i, side, i - at + 1 if style.max_bars else 0)
            if key not in cache:
                cache[key] = leave(style, bars[i - back:i + 1], side, i - at + 1)
            if cache[key]:
                out = after[1]
        if out is None:
            if trail:
                sl = trailed(side, entry, stop, bar[2] if side > 0 else bar[3], sl)
            continue
        r = ((out - entry) * side - entry * cost) / stop
        done.append(Trade(int(bars[at][0]), int(bar[0]), r, against))
        pos = None
    return done


def record(trades: list[Trade], middle: float) -> Record:
    total = peak = worst = 0.0
    for t in trades:
        total += t.r
        peak = max(peak, total)
        worst = min(worst, total - peak)
    late = sum(t.r for t in trades if t.opened >= middle)
    return Record(len(trades), sum(t.r > 0 for t in trades), round(total, 2), round(late, 2), round(worst, 2))


# On the broker's own candles ---------------------------------------------------

COUNTS = {"15m": 20000, "1h": 17000, "4h": 6000, "1d": 1500}


def history(terminal, symbol: str, timeframe: str) -> list[list[float]]:
    """As many candles as MetaTrader will give, waiting while it still fetches them."""
    from .terminal import Mt5Error

    count, best, tries = COUNTS[timeframe], [], 0
    while tries < 8:
        tries += 1
        try:
            bars = terminal.bars(symbol, timeframe, count)
        except Mt5Error:  # it refuses more than its "max bars in chart" setting
            count = max(count // 2, 500)
            continue
        if len(bars) >= count * 0.95 or (best and len(bars) <= len(best)):
            return bars
        best = bars
        time.sleep(PAUSE)
    return best


def study(bot, say=print) -> dict:
    """Test every style on every symbol it may trade. Returns the lessons to save."""
    from .judge import Lesson
    from .terminal import Mt5Error

    account = bot.terminal.account()
    bot._find_symbols()
    lessons = {}
    for info in bot.names.values():
        candles: dict[str, list] = {}
        for style in STYLES.values():
            if style.only and info.name not in bot._own(style):
                continue
            try:
                bot.terminal.watch(info.name)
                for tf in (style.timeframe, HIGHER[style.timeframe]):
                    if tf not in candles:
                        candles[tf] = history(bot.terminal, info.name, tf)
                bars, higher = candles[style.timeframe], candles[HIGHER[style.timeframe]]
                cost = bot.terminal.spread(info.name, style.timeframe) * SLIPPAGE
            except Mt5Error as e:
                say(f"{style.name} {info.name}: not tested, {e}")
                continue
            if len(bars) < style.bars + 500:
                say(f"{style.name} {info.name}: not tested, only {len(bars)} candles")
                continue
            middle, cache = (bars[style.bars][0] + bars[-1][0]) / 2, {}
            plain = simulate(style, bars, higher, cost, cache=cache)
            lesson = Lesson(
                record(plain, middle), record([t for t in plain if t.against], middle),
                record(simulate(style, bars, higher, cost, trail=True, cache=cache), middle),
            )
            days = (bars[-1][0] - bars[style.bars][0]) / 86400
            say(f"{style.name} {info.name}: {lesson.grade}. {lesson.all.text()} in {days:.0f} days"
                + (". A trailing stop helps" if lesson.trail_helps else ""))
            lessons[f"{style.name}:{info.name}"] = {k: asdict(v) for k, v in vars(lesson).items()}
    return {"version": VERSION, "server": account.server, "at": time.time(), "lessons": lessons}


class Study:
    """The lessons on disk, and the separate program that renews them once a week, so that
    working them out never holds up trading."""

    def __init__(self, path: Path, command: list[str]):
        self.path, self.command = path, command
        self.lessons: dict = {}
        self.server, self.at, self.stamp = "", 0.0, 0.0
        self.process = None
        self.tried = 0.0

    def load(self) -> bool:
        """Read the file if it is new. True if it was."""
        from .judge import Lesson

        try:
            stamp = self.path.stat().st_mtime
            if stamp == self.stamp:
                return False
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if raw["version"] != VERSION:
                return False
            self.lessons = {
                key: Lesson(**{k: Record(**v) for k, v in value.items()}) for key, value in raw["lessons"].items()
            }
            self.server, self.at, self.stamp = raw["server"], float(raw["at"]), stamp
            return True
        except FileNotFoundError:
            return False
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            log.warning("Could not read %s (%s)", self.path.name, type(e).__name__)
            return False

    def save(self, result: dict) -> None:
        self.path.parent.mkdir(exist_ok=True)
        draft = self.path.with_suffix(".tmp")
        draft.write_text(json.dumps(result), encoding="utf-8")
        os.replace(draft, self.path)

    def about(self, server: str, style: str, symbol: str):
        return self.lessons.get(f"{style}:{symbol}") if server == self.server else None

    def due(self, server: str) -> bool:
        now = time.time()
        return now - self.tried > RETRY and (server != self.server or now - self.at > RENEW)

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self) -> None:
        if self.running:
            return
        self.tried = time.time()
        quiet = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.process = subprocess.Popen(
            self.command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=quiet, cwd=self.path.parent.parent,
        )

    def failed(self) -> bool:
        """True once, when the program ended without a result."""
        if self.process is None or self.process.poll() is None:
            return False
        code, self.process = self.process.returncode, None
        return code != 0
