"""Test the MetaTrader 5 styles on past candles: "python -m bot mt5-backtest".

It follows the bot's own rules: a signal on a finished candle is filled at the next one's
opening price, the stop-loss and the target are checked against each candle's high and low,
a style rests after losses, and a coin only counts while it was among the biggest movers.
Each trade pays the spread and the financing of every night. Results are in R: 1R is what a
trade loses at its first stop-loss."""

import json
import logging
import math
import os
import subprocess
import time
from bisect import bisect_left, bisect_right
from dataclasses import asdict, dataclass
from pathlib import Path

from .judge import Lesson, Record
from .strategy import ema
from .styles import STYLES, Style, enough, leave, setup
from .terminal import Costs, Mt5Error

log = logging.getLogger(__name__)

SECONDS = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
HIGHER = {"15m": "1h", "1h": "4h", "4h": "1d", "1d": "1w"}  # the longer candles that show each style's trend
HIGHER_BARS = 300
MOVERS = "the biggest movers"  # the lessons take all coins together: the bot picks them by movement
MOVERS_SECONDS = 4 * 3600
LATE_ENTRY = 0.5  # no entry once the price has run this share of the stop distance already
VERSION = 4  # of the saved lessons: raise it when their form or the styles' rules change
SLIPPAGE = 1.5  # what a round trip costs, in spreads
SLIGHT = 0.1  # a result within this share of what the trade risked is neither a loss to rest after nor a win


# Rules that the bot and the test share -----------------------------------------


def longer_trend(closes: list[float]) -> int:
    """+1 above the 200-candle average of the longer candles, -1 below it, 0 if unknown."""
    if len(closes) < 250:
        return 0
    average = ema(closes[-HIGHER_BARS:], 200)[-1]
    return (closes[-1] > average) - (closes[-1] < average)


@dataclass(frozen=True)
class Lock:
    """How a stop-loss follows a trade that is ahead. `even` and `since` are shares of the
    trade's first stop distance."""

    even: float  # this far ahead, the stop goes to the entry price
    since: float  # this far ahead, it keeps a share of the best profit so far
    keep: float  # that share


# Chosen on past candles: of the ways to follow that were tried, this one gave back least of
# what the slower styles made. The tighter one is the owner's to choose, and cost more there.
FAST = Lock(0.75, 1.0, 0.25)
TIGHT = Lock(0.4, 0.4, 0.25)


def trailed(side: int, entry: float, stop: float, best: float, sl: float, lock: Lock = FAST) -> float:
    """Where a stop-loss that follows the price belongs once `best` was reached: at the entry
    price, or further on where it keeps its share of the best profit. Never further away than
    it is."""
    ahead = (best - entry) * side
    near = 1e-12 * abs(entry)  # a price that is there but for the rounding of a sum is there
    if ahead < lock.even * stop - near:
        return sl
    level = entry + (lock.keep * (best - entry) if ahead >= lock.since * stop - near else 0.0)
    return max(sl, level) if side > 0 else min(sl, level)


def biggest(moves: dict[str, float], most: int) -> list[str]:
    """The names that moved most, up or down."""
    return sorted(moves, key=lambda name: -abs(moves[name]))[:most]


# The test ------------------------------------------------------------------------


@dataclass(frozen=True)
class Trade:
    opened: int
    closed: int
    r: float
    against: bool  # against the longer trend


def simulate(style: Style, bars: list[list[float]], higher: list[list[float]], costs: Costs, rules,
             trail: bool = False, when=None, cache: dict | None = None) -> list[Trade]:
    """`rules` is the [mt5] part of the settings. `when` tells whether the bot may open a
    trade at a moment. `cache` may be shared by runs over the same candles, to save working
    out every signal again."""
    cache = {} if cache is None else cache
    step, longer = SECONDS[style.timeframe], SECONDS[HIGHER[style.timeframe]]
    ends, closes = [b[0] + longer for b in higher], [b[4] for b in higher]
    done, pos, back = [], None, style.bars - 1
    losses, rested = 0, 0.0

    for i in range(back, len(bars) - 1):
        bar, after = bars[i], bars[i + 1]
        if pos:
            side, entry, tp, at, stop, against = pos
            out, end = None, bar[0]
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
                    out, end = after[1], after[0]
            if out is None:
                if trail:
                    sl = trailed(side, entry, stop, bar[2] if side > 0 else bar[3], sl)
                continue
            nights = end // 86400 - bars[at][0] // 86400
            paid = costs.spread * SLIPPAGE - nights * (costs.long if side > 0 else costs.short)
            r = ((out - entry) * side - entry * paid) / stop
            done.append(Trade(int(bars[at][0]), int(end), r, against))
            # A trade that ended at about nothing, as most do behind a stop at the entry price, is
            # neither a loss to rest after nor a win.
            pos, losses = None, losses if abs(r) < SLIGHT else losses + 1 if r < 0 else 0
            if rules.cooldown_losses and losses >= rules.cooldown_losses:
                losses, rested = 0, after[0] + rules.cooldown_hours * 3600
            if end == after[0]:
                continue  # closed by a rule: the bot has dealt with this candle already
        if after[0] < rested or (when and not when(after[0])):
            continue
        if i not in cache:
            window = bars[i - back:i + 1]
            cache[i] = setup(style, window) if enough(style, window) else None
        plan = cache[i]
        if not plan or plan.doubt or abs(after[1] - bar[4]) > LATE_ENTRY * plan.stop:
            continue
        if costs.spread * after[1] > rules.max_spread * plan.stop:
            continue
        known = bisect_right(ends, bar[0] + step)  # candles that had finished by then
        trend = longer_trend(closes[max(0, known - HIGHER_BARS):known])
        target = after[1] + plan.side * plan.target if plan.target else None
        pos = (plan.side, after[1], target, i + 1, plan.stop, trend == -plan.side)
        sl = after[1] - plan.side * plan.stop
    return done


def record(trades: list[Trade], middle: float) -> Record:
    total = peak = worst = 0.0
    for t in sorted(trades, key=lambda t: t.closed):
        total += t.r
        peak = max(peak, total)
        worst = min(worst, total - peak)
    late = sum(t.r for t in trades if t.opened >= middle)
    return Record(len(trades), sum(t.r > 0 for t in trades), round(total, 2), round(late, 2), round(worst, 2))


def timetable(hourly: dict[str, list[list[float]]], most: int) -> dict[int, list[str]]:
    """The coins that were the biggest movers, every four hours, as the bot picks them: by
    the change over the last 25 finished hourly candles."""
    starts = {name: [b[0] for b in bars] for name, bars in hourly.items() if bars}
    if not starts:
        return {}
    first, last = min(s[0] for s in starts.values()), max(s[-1] for s in starts.values())
    picks = {}
    for t in range(first - first % MOVERS_SECONDS, last + 2 * MOVERS_SECONDS, MOVERS_SECONDS):
        moves = {}
        for name, begun in starts.items():
            k = bisect_right(begun, t - 3600) - 1  # the newest candle that had finished
            if k >= 24 and begun[k] > t - 86400 and hourly[name][k - 24][4] > 0:
                moves[name] = hourly[name][k][4] / hourly[name][k - 24][4] - 1
        if len(moves) * 2 >= len(starts):
            picks[t] = biggest(moves, most)
    return picks


# On the broker's own candles ---------------------------------------------------

COUNTS = {"15m": 20000, "1h": 24000, "4h": 6000, "1d": 3000, "1w": 900}
LEAST = 0.25  # with less than this share of the candles, a result would be luck
PAUSE = 5.0  # seconds between looks while MetaTrader fetches history
QUIET, LOOKS = 12, 180  # looks without anything new before that is taken as all, and looks at most
TRIES = 5


def fetch(terminal, wanted: list[tuple[str, str]], most: int) -> dict[tuple[str, str], list]:
    """The candles of every (symbol, timeframe). MetaTrader loads old ones in the background
    and meanwhile answers with the few it has, or not at all. So a short answer only counts
    once nothing has grown for a minute. It refuses to give more than `most` at once."""
    found, left, quiet = {key: [] for key in wanted}, list(wanted), 0
    for look in range(LOOKS):
        if look:
            time.sleep(PAUSE)
        try:
            terminal.account()  # connects again after a fault
        except Mt5Error as e:
            log.warning("%s", e)
            continue
        grew = False
        for symbol, timeframe in list(left):
            count = min(COUNTS[timeframe], most)
            try:
                terminal.watch(symbol)
                bars = terminal.bars(symbol, timeframe, count)
            except Mt5Error:
                continue
            if len(bars) > len(found[symbol, timeframe]):
                found[symbol, timeframe], grew = bars, True
            if len(bars) >= count * 0.95:
                left.remove((symbol, timeframe))
        quiet = 0 if grew else quiet + 1
        if not left or quiet >= QUIET:
            break
    return found


def patiently(terminal, ask):
    """MetaTrader is out of reach now and then: connect again and repeat."""
    for left in reversed(range(TRIES)):
        try:
            terminal.account()
            return ask()
        except Mt5Error as e:
            log.warning("%s", e)
            if not left:
                raise
            time.sleep(PAUSE)


def study(bot, say=print) -> dict:
    """Test every style wherever it may trade. Returns the lessons to save, and what could
    not be tested."""
    terminal, rules = bot.terminal, bot.m
    server = patiently(terminal, terminal.account).server
    patiently(terminal, bot._find_symbols)
    most = patiently(terminal, terminal.most_bars)
    names = {want: symbol.name for want, symbol in bot.names.items()}
    coins = [names[want] for want in rules.crypto if want in names]
    say(f"Loading the candles of {len(names)} symbols ...")
    candles, costs = fetch(terminal, [(name, tf) for name in names.values() for tf in COUNTS], most), {}
    for name in names.values():
        try:
            costs[name] = patiently(terminal, lambda: terminal.costs(name))
        except Mt5Error as e:
            say(f"{name}: left out, {e}")
    if patiently(terminal, terminal.account).server != server:
        raise Mt5Error("MetaTrader 5 was signed in to another broker during the test")
    picks = timetable({name: candles[name, "1h"] for name in coins}, rules.movers)
    lessons, missing = {}, {}
    hint = ""
    if most < max(COUNTS.values()):
        hint = '. In MetaTrader, under Tools, Options, Charts, raise "Max. bars in chart" and then restart it'
    for style in STYLES.values():
        tf, longer = style.timeframe, HIGHER[style.timeframe]
        own = bot._own(style) if style.only else [names[want] for want in (rules.gold,) if want in names]
        places = {name: [name] for name in own} | ({MOVERS: coins} if coins and not style.only else {})
        for place, members in places.items():
            begin, fit = min(picks, default=math.inf) if place == MOVERS else 0, {}
            short = ""  # the longer candles that show the trend, where it is they that are too few
            for name in members:
                bars = candles[name, tf]
                tested = len(bars) - max(style.bars, bisect_left(bars, [begin]))
                if tested > 0 and name in costs and len(candles[name, longer]) >= HIGHER_BARS:
                    fit[name] = tested
                else:
                    missing[f"{style.name}:{name}"] = "MetaTrader gave too few candles" + hint
                    if tested > 0 and name in costs:
                        short = (f"MetaTrader gave {len(candles[name, longer]):,} of the {HIGHER_BARS} {longer} "
                                 "candles that show the longer trend") + hint
            got, asked = sum(fit.values()), (COUNTS[tf] - style.bars) * len(members)
            if len(fit) * 2 < len(members) or got < asked * LEAST:
                few = f"MetaTrader gave {got:,} of {asked:,} candles" + hint
                missing[f"{style.name}:{place}"] = short if short and len(members) == 1 else few
                continue
            plain, trail = [], []
            for name in fit:
                cache = {}
                when = (lambda t: name in picks.get(t - t % MOVERS_SECONDS, ())) if place == MOVERS else None
                for trades, trailing in ((plain, False), (trail, True)):
                    trades += simulate(style, candles[name, tf], candles[name, longer], costs[name], rules,
                                       trailing, when, cache)
            start = min(candles[name, tf][-tested][0] for name, tested in fit.items())
            end = max(candles[name, tf][-1][0] for name in fit)
            middle = (start + end) / 2
            lesson = Lesson(record(plain, middle), record([t for t in plain if t.against], middle), record(trail, middle))
            say(f"{style.name} on {place}: {lesson.grade}. {lesson.all.text()} in {(end - start) / 86400:.0f} days"
                + (". A trailing stop helps" if lesson.trail_helps else ""))
            lessons[f"{style.name}:{place}"] = {part: asdict(found) for part, found in vars(lesson).items()}
    return {"server": server, "at": time.time(), "lessons": lessons, "missing": missing}


@dataclass(frozen=True)
class Known:
    """What was learnt from one broker's prices."""

    at: float
    lessons: dict[str, Lesson]
    missing: dict[str, str]  # what could not be tested last time, and why


class Study:
    """The lessons on disk, for each broker, and the separate program that renews them, so
    that working them out never holds up trading."""

    def __init__(self, path: Path, command: list[str]):
        self.path, self.command = path, command
        self.known: dict[str, Known] = {}
        self.stamp = 0.0
        self.process = None
        self.tried: dict[str, float] = {}  # when the program was last started, for each broker

    def _read(self) -> dict:
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        return raw["servers"] if raw["version"] == VERSION else {}

    def load(self) -> bool:
        """Read the file if it is new. True if it was."""
        try:
            stamp = self.path.stat().st_mtime
            if stamp == self.stamp:
                return False
            self.known = {
                server: Known(
                    float(raw["at"]),
                    {key: Lesson(**{k: Record(**v) for k, v in lesson.items()}) for key, lesson in raw["lessons"].items()},
                    dict(raw["missing"]),
                ) for server, raw in self._read().items()
            }
            self.stamp = stamp
            return True
        except OSError:  # not there yet
            return False
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            self.stamp = stamp
            log.warning("Could not read %s (%s)", self.path.name, type(e).__name__)
            return False

    def save(self, result: dict) -> None:
        """What could not be tested this time keeps its earlier lesson."""
        try:
            servers = self._read()
        except (OSError, ValueError, KeyError, TypeError):
            servers = {}
        earlier = servers.get(result["server"], {}).get("lessons", {})
        kept = {key: lesson for key, lesson in earlier.items() if key in result["missing"]}
        servers[result["server"]] = {"at": result["at"], "lessons": kept | result["lessons"], "missing": result["missing"]}
        self.path.parent.mkdir(exist_ok=True)
        draft = self.path.with_suffix(".tmp")
        draft.write_text(json.dumps({"version": VERSION, "servers": servers}), encoding="utf-8")
        for left in reversed(range(TRIES)):
            try:
                os.replace(draft, self.path)
                break
            except PermissionError:  # on Windows, while a virus scanner or the bot has the file open
                if not left:
                    raise
                time.sleep(PAUSE)

    def about(self, server: str, style: str, place: str) -> Lesson | None:
        known = self.known.get(server)
        return known.lessons.get(f"{style}:{place}") if known else None

    def due(self, server: str) -> bool:
        """At once for a broker that is not known, then every hour until it is. The next day
        if something could not be tested, or else after a week."""
        known, now = self.known.get(server), time.time()
        waited = now - self.tried.get(server, 0.0)
        if known is None:
            return waited > 3600
        return waited > 86400 and now - known.at > (86400 if known.missing else 7 * 86400)

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self, server: str) -> None:
        self.tried[server] = time.time()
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
