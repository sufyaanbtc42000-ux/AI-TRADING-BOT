"""The trading styles of the MetaTrader 5 mode. Each one looks at finished candles only and
says whether the newest of them is a reason to buy or to sell short."""

from dataclasses import dataclass

from .strategy import atr, ema, rsi

BARS = 650  # enough for the 200-candle average to settle


@dataclass(frozen=True)
class Style:
    name: str
    timeframe: str  # the candles it reads
    stop_atr: float  # stop-loss distance in ATRs
    target: float  # take-profit as a multiple of the stop distance, 0 for none
    max_bars: int  # close after this many candles, 0 for no limit
    about: str
    bars: int = BARS  # candles it reads
    only: tuple[str, ...] = ()  # the symbols it keeps to, as config.toml names them; empty for all


@dataclass(frozen=True)
class Setup:
    side: int  # +1 buy, -1 sell short
    stop: float  # distance from the entry price to the stop-loss
    target: float  # distance to the take-profit, 0 for none
    doubt: str = ""  # the one rule this setup breaks, if it is only nearly right


NITRO = Style("nitro", "15m", 1.5, 2.0, 32, "fast breakouts on 15-minute candles, many trades")
MODERATE = Style("moderate", "1h", 2.5, 0.0, 0, "trend following on 1-hour candles")
SNIPER = Style("sniper", "4h", 2.0, 3.0, 0, "few trades: a pullback that ends inside a 4-hour trend")
# The 987-candle average needs a long run of candles before its value has settled.
EMA = Style("ema", "1h", 2.5, 0.0, 0, "the 20, 55, 200, 233 and 987 EMAs in line, on BTC and gold only",
            bars=3000, only=("gold", "BTCUSD"))
# The long view: Moderate's rules on daily candles. A few trades a year, each held for weeks.
SWING = Style("swing", "1d", 2.5, 0.0, 0, "the long view: trend following on daily candles, held for weeks, "
              "on BTC and gold only", only=("gold", "BTCUSD"))
STYLES = {s.name: s for s in (NITRO, MODERATE, SNIPER, EMA, SWING)}  # new ones go last: the order numbers trades
EMA_WARMUP = 2500
COLOUR = 3  # the 55 EMA's colour is its direction over this many candles
WARMUP = 600
BREAKOUT = 20  # Nitro: a close beyond the highest or lowest of this many candles


def _lines(candles):
    closes = [c[4] for c in candles]
    return closes, ema(closes, 20), ema(closes, 50), ema(closes, 200)


NEAR = 0.5  # a trend rule missed by less than this many ATRs is "nearly right"
PULLBACK = 6  # candles looked back over to see how deep a pullback went


def _in_line(closes, lines, i: int, unit: float) -> tuple[int, str]:
    """The EMA style at candle i: +1 or -1 when every line agrees, with a doubt when only
    the 987 EMA is missed, and by a little."""
    e20, e55, e200, e233, e987 = lines
    for side in (1, -1):
        if (e55[i] - e55[i - COLOUR]) * side > 0 and (e20[i] - e200[i]) * side > 0 and (closes[i] - e233[i]) * side > 0:
            gap = (e987[i] - closes[i]) * side / unit
            if gap < 0:
                return side, ""
            if gap < NEAR:
                return side, "the price is just on the wrong side of the golden 987 EMA"
    return 0, ""


def _ema_lines(candles):
    closes = [c[4] for c in candles]
    return closes, [ema(closes, n) for n in (20, 55, 200, 233, 987)]


def long_views(candles: list[list[float]]) -> list[int]:
    """Where the candles pointed at each of them, as the long view reads them: +1 while it
    would hold a bought trade (the 20-candle average above the 50, the price above the 200),
    -1 for one sold short, 0 for neither."""
    closes, fast, slow, trend = _lines(candles)
    return [(f > s and c > t) - (f < s and c < t) for c, f, s, t in zip(closes, fast, slow, trend)]


SETTLED = 200  # candles before the slowest of the three averages says anything
AHEAD = 21  # candles after which a long view is judged: a month of trading days


def view_record(candles: list[list[float]]) -> dict[int, tuple[int, int]]:
    """How the long view did in these candles, for +1 and for -1: on how many of the candles
    that pointed that way the price was further that way AHEAD candles later, and out of how many."""
    record = {1: [0, 0], -1: [0, 0]}
    views = long_views(candles) if len(candles) > SETTLED + AHEAD else []
    for i in range(SETTLED, len(candles) - AHEAD):
        if views[i]:
            record[views[i]][0] += (candles[i + AHEAD][4] - candles[i][4]) * views[i] > 0
            record[views[i]][1] += 1
    return {side: (right, of) for side, (right, of) in record.items()}


def needed(style: Style) -> int:
    """How many finished candles a style needs before it can say anything."""
    return EMA_WARMUP if style is EMA else WARMUP


def enough(style: Style, candles) -> bool:
    return len(candles) >= needed(style)


def setup(style: Style, candles: list[list[float]]) -> Setup | None:
    """What the newest finished candle calls for, if anything."""
    if not enough(style, candles):
        return None
    if style is EMA:
        unit = atr(candles, 14)[-1]
        if not unit > 0:
            return None
        closes, lines = _ema_lines(candles)
        side, doubt = _in_line(closes, lines, -1, unit)
        # Only the candle on which the lines come into line is a signal: fully, or nearly
        # when they were not even nearly in line before.
        before = _in_line(closes, lines, -2, unit)
        if not side or (before[0] == side and (doubt or not before[1])):
            return None
        return Setup(side, unit * style.stop_atr, 0.0, doubt)
    closes, fast, slow, trend = _lines(candles)
    unit = atr(candles, 14)[-1]
    size = unit * style.stop_atr
    if not size > 0:
        return None
    side, doubt = 0, ""
    if style is NITRO:
        before = candles[-1 - BREAKOUT:-1]
        side = (closes[-1] > max(c[2] for c in before)) - (closes[-1] < min(c[3] for c in before))
        gap = (slow[-1] - closes[-1]) * side / unit
        if side and gap >= NEAR:
            side = 0
        elif side and gap >= 0:
            doubt = "the breakout is just on the wrong side of the 50-candle average"
    elif style in (MODERATE, SWING):
        side = (fast[-2] <= slow[-2] and fast[-1] > slow[-1]) - (fast[-2] >= slow[-2] and fast[-1] < slow[-1])
        gap = (trend[-1] - closes[-1]) * side / unit
        if side and gap >= NEAR:
            side = 0
        elif side and gap >= 0:
            doubt = "the price is just on the wrong side of the 200-candle average"
    else:
        strength = rsi(closes, 14)
        up = slow[-1] > trend[-1] and closes[-1] > trend[-1]
        down = slow[-1] < trend[-1] and closes[-1] < trend[-1]
        # A pullback that ends is clean from below 40 (above 60 in a downtrend), and
        # only shallow from below 45 (above 55).
        if up and strength[-2] < 40 <= strength[-1]:
            side = 1
        elif down and strength[-2] > 60 >= strength[-1]:
            side = -1
        elif up and 40 <= (low := min(strength[-1 - PULLBACK:-1])) and strength[-2] < 45 <= strength[-1]:
            side, doubt = 1, f"the pullback was shallow (RSI only fell to {low:.0f})"
        elif down and 60 >= (high := max(strength[-1 - PULLBACK:-1])) and strength[-2] > 55 >= strength[-1]:
            side, doubt = -1, f"the pullback was shallow (RSI only rose to {high:.0f})"
    return Setup(side, size, size * style.target, doubt) if side else None


def leave(style: Style, candles: list[list[float]], side: int, bars_held: int) -> str:
    """Why an open trade should be closed now, or an empty string. The stop-loss and the
    take-profit rest with the broker and need no help from here."""
    if style.max_bars and bars_held >= style.max_bars:
        return "time is up"
    if style is EMA and len(candles) >= WARMUP:  # the exit lines need no long run of candles
        closes, (e20, e55, e200, _e233, _e987) = _ema_lines(candles)
        if (e55[-1] - e55[-1 - COLOUR]) * side < 0:
            return "the 55 EMA changed colour"
        if (e20[-1] - e200[-1]) * side < 0:
            return "the 20 EMA crossed the 200"
    if style in (MODERATE, SWING) and len(candles) >= WARMUP:
        _closes, fast, slow, _trend = _lines(candles)
        if (fast[-1] - slow[-1]) * side < 0:
            return "trend ended"
    return ""
